# app/services/canal_service.py
"""
Lógica del CANAL DE ENTRADA de la IA (módulo G, CU16) — CICLO 2.

ARCHIVO NUEVO del Ciclo 2 (no existe en el Ciclo 1): la tabla
`interacciones_ia` del Ciclo 1 mezclaba mensaje, contexto y acción; el
rediseño del módulo G separa la CONVERSACIÓN (colección mensajes_chat) y
el CONTEXTO (contextos_ia, gestor_contexto_service). Este service es la
PUERTA del chat: recibe el prompt (TEXTO o VOZ ya transcrito), persiste
los mensajes del usuario y de la IA, y deriva cada turno al destino que
corresponda:

- id_diagrama presente  → AGENTE DEV (orquestador_agente_service, CU18,
  Tanda 16): el turno llega con el contexto armado por el gestor (CU17)
  y vuelve con acciones propuestas SIN aplicar (ninguna acción se aplica
  sola: el usuario confirma por ids de AccionIA).
- id_diagrama ausente   → CHAT GENERAL: el propio canal habla con la
  cadena de proveedores (conmutación por IAIndisponibleError, mismo
  patrón de ServicioEmbeddings) usando el prompt SISTEMA_CHAT_GENERAL.
  No propone acciones (acciones_propuestas=[] y requiere_confirmacion=
  False en la RespuestaIA).
- PreguntaGuiaRequest   → ASISTENTE GUÍA (asistente_guia_service, CU23,
  Tanda 17): solo lectura, devuelve texto + sugerencias.

Decisiones de diseño:
- EL CANAL ES EL DUEÑO DE mensajes_chat: TODA escritura de la
  conversación (USUARIO y ASISTENTE) pasa por aquí, también en los turnos
  del agente y de la guía — los services destino solo hablan con motores
  y con sus propias colecciones (acciones_ia en T16).
- El mensaje USUARIO se persiste ANTES de llamar al motor y la respuesta
  ASISTENTE se persiste con el modelo que REALMENTE respondió
  (RespuestaProveedorIA / contrato T16-T17): si la IA falla, la
  conversación queda intacta y el turno se puede reintentar.
- El contexto se arma ANTES de persistir el mensaje del usuario (el
  gestor lee la ventana del historial): así el mensaje nuevo no puede
  aparecer duplicado dentro de su propia ventana. Por eso el
  id_mensaje_origen se entrega al orquestador/guía después de armar.
- id_proyecto del mensaje: PromptIARequest no lo trae; con id_diagrama se
  DERIVA del diagrama (gestor.preparar_* lo valida y lo devuelve en
  TurnoContexto). En la guía se respeta el id_proyecto del request solo
  si no hay diagrama.
- origen del mensaje ASISTENTE es siempre "TEXTO" (origen describe por
  dónde entró el mensaje del usuario; la respuesta de la IA es texto).
- VOZ: transcribir_audio() delega en ServicioTranscripcion (faster-whisper
  local, sección VOZ_* del config) y mapea la dataclass Transcripcion al
  esquema TranscripcionVozResponse. El texto salido de la transcripción
  viaja después como PromptIARequest(origen="VOZ").
- ERRORES DE LA CAPA IA: ErrorIA e IAIndisponibleError se PROPAGAN tal
  cual (contrato del módulo G); el mapeo HTTP (503/502) se registra en
  main.py junto a los routers (Tanda 19).
- DERIVACIÓN con import DIFERIDO: orquestador (T16) y guía (T17) se
  importan dentro de los métodos — igual que construir_cadena() importa
  a sus proveedores — para no crear dependencias circulares con services
  que a su vez consumen el gestor de contexto. Contrato esperado:
    orquestador.procesar_turno(id_usuario=, id_diagrama=, mensajes=,
        id_mensaje_origen=) → objeto con texto_respuesta,
        acciones_propuestas, modelo, requiere_confirmacion
    guia.responder(id_usuario=, mensajes=, id_mensaje_origen=)
        → objeto con texto_respuesta, sugerencias, modelo
- SIN ESTADO, con costuras de PRUEBA (`gestor`, `transcriptor`, `cadena`
  inyectables); en producción se omiten y se construye todo real.
"""

from typing import List, Optional, Sequence

import logging

from beanie import PydanticObjectId

from app.core.exceptions import ForbiddenError, NotFoundError
from app.ia.confirmaciones import clasificar_confirmacion, etiqueta_accion
from app.ia.llm_provider import (
    IAIndisponibleError,
    LlmProvider,
    RespuestaProveedorIA,
    construir_cadena,
)
from app.ia.transcriptor_voz import ServicioTranscripcion
from app.models.accion_ia import AccionIA
from app.models.mensaje_chat import MensajeChat
from app.models.usuario import Usuario
from app.repositories.accion_ia_repository import AccionIARepository
from app.repositories.diagrama_repository import DiagramaRepository
from app.repositories.mensaje_chat_repository import MensajeChatRepository
from app.repositories.proyecto_repository import MiembroProyectoRepository
from app.schemas.agente_schema import AccionIAPropuesta, RespuestaIA
from app.schemas.asistente_guia_schema import (
    PreguntaGuiaRequest,
    RespuestaGuiaResponse,
)
from app.schemas.canal_schema import (
    MensajeChatResponse,
    PromptIARequest,
    TranscripcionVozResponse,
)
from app.services.gestor_contexto_service import GestorContextoService
from app.websocket.connection_manager import manager
from app.websocket.events import build_message

logger = logging.getLogger("devforge.canal")

# Tope de lectura para armar el chat general en memoria (misma razón que
# LIMITE_LECTURA_GENERAL del gestor: el repo no filtra id_diagrama=None).
LIMITE_CHAT_GENERAL = 200

# Tope de acciones pendientes a aplicar en UNA confirmación por texto
# (defensa: un lote desbocado del modelo no puede mutar el lienzo 500
# veces de una sola vez; lo demás queda pendiente para otra confirmación).
TOPE_APLICACION_POR_TEXTO = 30

# Identidad pública del Agente Dev en el canal grupal (CU16, v2): los
# mensajes ASISTENTE se muestran con este nombre (el id_usuario sigue
# siendo el del turno, pero el rol ASISTENTE manda en la UI).
NOMBRE_AGENTE_DEV = "Agente Dev"


# ======================================================================
# v4.3 — Nombres visibles del canal grupal (CU16)
# ======================================================================
async def _nombre_de_usuario(usuario_id: PydanticObjectId) -> Optional[str]:
    """nombre_completo de un Usuario (None si ya no existe)."""
    try:
        usuario = await Usuario.get(usuario_id)
    except Exception:  # noqa: BLE001 — el nombre nunca debe romper el turno
        return None
    return usuario.nombre_completo if usuario else None


async def _nombres_por_ids(ids: list[PydanticObjectId]) -> dict[str, str]:
    """
    Lookup masivo {id_hex: nombre_completo} para pintar el historial del
    canal grupal: cada burbuja necesita QUIÉN preguntó (los mensajes
    ASISTENTE se muestran con la identidad del Agente Dev).
    """
    limpios = [i for i in ids if i is not None]
    if not limpios:
        return {}
    try:
        usuarios = await Usuario.find({"_id": {"$in": limpios}}).to_list()
    except Exception:  # noqa: BLE001 — el historial nunca debe reventar
        return {}
    return {str(u.id): u.nombre_completo for u in usuarios}


async def _ids_mensajes_con_pendientes(
    diagrama_id: PydanticObjectId,
) -> set[str]:
    """
    v4.4 — ids (hex) de los mensajes ASISTENTE que aún tienen AccionIA en
    estado PROPUESTA: alimenta `tiene_acciones_pendientes` del historial
    para que el botón "Aplicar al diagrama" aparezca incluso cuando las
    acciones no viajan embebidas (turnos viejos, burbujas por WS).
    """
    try:
        pendientes = await AccionIARepository().list_pendientes_by_diagrama(
            diagrama_id
        )
    except Exception:  # noqa: BLE001 — el flag nunca rompe el historial
        return set()
    return {
        str(a.id_mensaje)
        for a in pendientes[:200]
        if a.id_mensaje is not None
    }


# ======================================================================
# CanalService
# ======================================================================
class CanalService:
    """Puerta de entrada del chat con la IA (CU16): voz, mensajes y
    derivación al Agente Dev, al chat general o al Asistente Guía."""

    def __init__(
        self,
        gestor: Optional[GestorContextoService] = None,
        transcriptor: Optional[ServicioTranscripcion] = None,
        cadena: Optional[List[LlmProvider]] = None,
    ) -> None:
        """
        Costuras de PRUEBA: `gestor`, `transcriptor` y `cadena` permiten
        inyectar dobles en el arnés; en producción se omiten y se
        construyen las piezas reales (GestorContextoService,
        ServicioTranscripcion y construir_cadena()).
        """
        self.mensajes = MensajeChatRepository()
        self.diagramas = DiagramaRepository()
        self.miembros = MiembroProyectoRepository()
        self.gestor = gestor or GestorContextoService()
        self.transcriptor = transcriptor or ServicioTranscripcion()
        self._cadena_inyectada = cadena

    # ==================================================================
    # VOZ (CU16): audio → texto local
    # ==================================================================
    async def transcribir_audio(self, bytes_audio: bytes) -> TranscripcionVozResponse:
        """
        Transcribe audio con faster-whisper (LOCAL). El frontend muestra
        el texto editable y lo envía como PromptIARequest(origen="VOZ").
        Los errores de la capa IA (ErrorIA: voz deshabilitada, librería
        ausente, audio vacío/silencio) se propagan tal cual.
        """
        transcripcion = await self.transcriptor.transcribir(bytes_audio)
        return TranscripcionVozResponse(
            texto_transcrito=transcripcion.texto,
            motor=transcripcion.motor,
            idioma_detectado=transcripcion.idioma_detectado,
            duracion_audio_seg=transcripcion.duracion_audio_seg,
            tiempo_transcripcion_seg=transcripcion.tiempo_procesamiento_seg,
        )

    # ==================================================================
    # ENTRADA DEL CANAL (CU16)
    # ==================================================================
    async def procesar_prompt(
        self,
        usuario_id: PydanticObjectId,
        datos: PromptIARequest,
    ) -> RespuestaIA:
        """
        Punto de entrada del prompt de voz/texto (PromptIARequest):
        deriva al AGENTE DEV si el prompt llega con id_diagrama, o al
        CHAT GENERAL si no. La respuesta NUNCA trae acciones aplicadas.
        """
        if datos.id_diagrama is not None:
            return await self._procesar_turno_agente(usuario_id, datos)
        return await self._procesar_chat_general(usuario_id, datos)

    async def procesar_pregunta_guia(
        self,
        usuario_id: PydanticObjectId,
        datos: PreguntaGuiaRequest,
    ) -> RespuestaGuiaResponse:
        """
        Canal del ASISTENTE GUÍA (CU16 → CU23, solo lectura). La pregunta
        entra como MensajeChat (rol USUARIO) y la respuesta se persiste
        como MensajeChat (rol ASISTENTE, modelo registrado).
        """
        if datos.id_diagrama is not None:
            turno = await self.gestor.preparar_turno_guia(
                usuario_id,
                datos.texto_pregunta,
                id_diagrama=datos.id_diagrama,
            )
            id_proyecto = turno.id_proyecto
        else:
            turno = await self.gestor.preparar_turno_guia(
                usuario_id,
                datos.texto_pregunta,
                id_proyecto=datos.id_proyecto,
            )
            id_proyecto = datos.id_proyecto

        mensaje_usuario = await self._crear_mensaje(
            usuario_id,
            datos.texto_pregunta,
            origen="TEXTO",
            id_proyecto=id_proyecto,
            id_diagrama=datos.id_diagrama,
            rol="USUARIO",
        )

        # Import DIFERIDO: asistente_guia_service llega en la Tanda 17.
        from app.services.asistente_guia_service import AsistenteGuiaService

        resultado = await AsistenteGuiaService().responder(
            id_usuario=usuario_id,
            mensajes=turno.mensajes,
            id_mensaje_origen=mensaje_usuario.id,
        )

        mensaje_asistente = await self._crear_mensaje(
            usuario_id,
            resultado.texto_respuesta,
            origen="TEXTO",
            id_proyecto=id_proyecto,
            id_diagrama=datos.id_diagrama,
            rol="ASISTENTE",
            modelo=resultado.modelo,
        )
        # Canal grupal (CU16, v2): la respuesta de la guía también se ve
        # en vivo si la pregunta se hizo con un diagrama abierto.
        if datos.id_diagrama is not None:
            await _difundir_mensaje_canal(
                id_diagrama=datos.id_diagrama,
                mensaje=mensaje_asistente,
                autor="Asistente Guía",
            )
        return RespuestaGuiaResponse(
            id_mensaje=mensaje_asistente.id,
            texto_respuesta=resultado.texto_respuesta,
            sugerencias=list(resultado.sugerencias),
            modelo=resultado.modelo,
        )

    # ==================================================================
    # LECTURAS DE LA CONVERSACIÓN
    # ==================================================================
    async def listar_historial(
        self,
        diagrama_id: PydanticObjectId,
        *,
        usuario_id: PydanticObjectId,
        skip: int = 0,
        limit: int = 50,
    ) -> Sequence[MensajeChatResponse]:
        """
        Historial del chat de un diagrama (miembros del proyecto), el más
        nuevo primero (mismo orden que devuelven los repositorios).
        v4.3: cada mensaje trae su AUTOR (nombre_completo) para que TODOS
        los miembros vean quién preguntó en cada burbuja del canal.
        """
        diagrama = await self.diagramas.get_by_id(diagrama_id)
        if diagrama is None:
            raise NotFoundError("Diagrama no encontrado")
        await self._require_miembro_lectura(diagrama.id_proyecto, usuario_id)
        items = await self.mensajes.list_by_diagrama(
            diagrama_id, skip=skip, limit=limit
        )
        nombres = await _nombres_por_ids([m.id_usuario for m in items])
        # v4.4 — mensajes ASISTENTE con acciones PROPUESTA sin resolver:
        # la burbuja del historial muestra el botón "Aplicar al diagrama"
        # aunque las acciones no viajen embebidas (el cliente las lista
        # por id_mensaje al confirmar).
        pendientes_por_mensaje = await _ids_mensajes_con_pendientes(diagrama_id)
        resultados: list[MensajeChatResponse] = []
        for m in items:
            fila = MensajeChatResponse.model_validate(m)
            fila.autor = nombres.get(str(m.id_usuario))
            if m.rol == "ASISTENTE" and not fila.autor:
                fila.autor = NOMBRE_AGENTE_DEV
            fila.tiene_acciones_pendientes = (
                m.rol == "ASISTENTE"
                and str(m.id) in pendientes_por_mensaje
            )
            resultados.append(fila)
        return resultados

    async def listar_chat_general(
        self,
        usuario_id: PydanticObjectId,
        *,
        skip: int = 0,
        limit: int = 50,
    ) -> Sequence[MensajeChatResponse]:
        """
        Mensajes del chat GENERAL del usuario (sin diagrama). El
        repositorio no tiene el filtro id_diagrama IS NULL (capa cerrada
        en la Tanda 10): se filtra en memoria sobre una lectura acotada
        (LIMITE_CHAT_GENERAL).
        """
        leidos = await self.mensajes.list_by_usuario(
            usuario_id, skip=0, limit=LIMITE_CHAT_GENERAL
        )
        generales = [m for m in leidos if m.id_diagrama is None]
        return [
            MensajeChatResponse.model_validate(m)
            for m in generales[skip : skip + limit]
        ]

    async def obtener_mensaje(
        self,
        mensaje_id: PydanticObjectId,
        *,
        usuario_id: PydanticObjectId,
    ) -> MensajeChatResponse:
        """Devuelve un mensaje del chat (solo su dueño)."""
        mensaje = await self.mensajes.get_by_id(mensaje_id)
        if mensaje is None:
            raise NotFoundError("Mensaje no encontrado")
        if mensaje.id_usuario != usuario_id:
            # v4.4: un miembro del proyecto puede leer turnos ajenos del
            # canal grupal (necesita ver/confirmar las propuestas).
            if mensaje.id_diagrama is None:
                raise ForbiddenError(
                    "No puede consultar mensajes de otro usuario"
                )
            diagrama_ajeno = await self.diagramas.get_by_id(
                mensaje.id_diagrama
            )
            if diagrama_ajeno is None:
                raise NotFoundError("Recurso no encontrado")
            await self._require_miembro_lectura(
                diagrama_ajeno.id_proyecto, usuario_id
            )
        fila = MensajeChatResponse.model_validate(mensaje)
        fila.autor = await _nombre_de_usuario(mensaje.id_usuario)
        if mensaje.rol == "ASISTENTE" and not fila.autor:
            fila.autor = NOMBRE_AGENTE_DEV
        if mensaje.rol == "ASISTENTE" and mensaje.id_diagrama is not None:
            pendientes = await _ids_mensajes_con_pendientes(
                mensaje.id_diagrama
            )
            fila.tiene_acciones_pendientes = str(mensaje.id) in pendientes
        return fila

    async def acciones_del_turno(
        self,
        mensaje_id: PydanticObjectId,
        *,
        usuario_id: PydanticObjectId,
        skip: int = 0,
        limit: int = 50,
    ) -> List[AccionIA]:
        """
        v4: acciones propuestas en el turno de UN mensaje, tolerando AMBOS
        vínculos:
        - turnos nuevos: las acciones están ligadas al mensaje ASISTENTE
          (el canal las revincula al crear la respuesta);
        - turnos viejos (pre-v4): quedaron ligadas al mensaje USUARIO
          (id_mensaje_origen). Si el mensaje pedido es ASISTENTE y no hay
          acciones con su id, se resuelve el mensaje USUARIO del mismo
          turno (mismo autor y diagrama, el más reciente ANTERIOR a la
          respuesta) y se listan sus acciones.
        """
        mensaje = await self.mensajes.get_by_id(mensaje_id)
        if mensaje is None:
            raise NotFoundError("Mensaje no encontrado")
        es_dueno = mensaje.id_usuario == usuario_id
        if not es_dueno:
            # v4.4 — CANAL GRUPAL: el turno puede ser de OTRO miembro (la
            # propuesta llegó por el WS del canal y cualquiera puede
            # aplicarla). Basta membresía de lectura del proyecto del
            # diagrama; sin diagrama (chat general) sigue siendo solo del
            # dueño.
            if mensaje.id_diagrama is None:
                raise ForbiddenError(
                    "No puede consultar acciones de otro usuario"
                )
            diagrama_turno = await self.diagramas.get_by_id(
                mensaje.id_diagrama
            )
            if diagrama_turno is None:
                raise NotFoundError("Recurso no encontrado")
            await self._require_miembro_lectura(
                diagrama_turno.id_proyecto, usuario_id
            )

        repo = AccionIARepository()
        acciones = await repo.list_by_mensaje(
            mensaje_id, skip=skip, limit=limit
        )
        if (
            not acciones
            and es_dueno
            and mensaje.rol == "ASISTENTE"
            and mensaje.id_diagrama is not None
        ):
            origen = await self._mensaje_usuario_del_turno(mensaje)
            if origen is not None:
                acciones = await repo.list_by_mensaje(
                    origen.id, skip=skip, limit=limit
                )
        return list(acciones)

    async def _mensaje_usuario_del_turno(
        self, mensaje_asistente: MensajeChat
    ) -> Optional[MensajeChat]:
        """
        Mensaje USUARIO que originó una respuesta ASISTENTE (mismo autor,
        mismo diagrama, el más reciente anterior a la respuesta). Es el
        fallback para turnos creados antes de la revinculación v4.
        """
        if mensaje_asistente.id_diagrama is None:
            return None
        previos = await self.mensajes.list_by_diagrama(
            mensaje_asistente.id_diagrama, skip=0, limit=200
        )
        for m in previos:  # vienen del más nuevo al más viejo
            if (
                m.created_at
                and mensaje_asistente.created_at
                and m.created_at < mensaje_asistente.created_at
                and m.id_usuario == mensaje_asistente.id_usuario
                and m.rol == "USUARIO"
            ):
                return m
        return None

    # ==================================================================
    # HELPERS INTERNOS
    # ==================================================================
    async def _procesar_turno_agente(
        self,
        usuario_id: PydanticObjectId,
        datos: PromptIARequest,
    ) -> RespuestaIA:
        """Turno del AGENTE DEV (CU16 → CU18) con diagrama abierto."""
        # 0. v4.4 — CONFIRMACIÓN POR TEXTO (fin del bucle del caso
        #    "Horario"): si el usuario confirma con texto ("confirmado",
        #    "ok crealo", "dale"...) y el diagrama tiene acciones
        #    PROPUESTA pendientes, el CANAL las aplica DIRECTAMENTE con el
        #    ejecutor — SIN llamar al LLM (rápido, determinista y sin más
        #    prosa falsa de "aplico..."). Si rechaza ("no", "cancela",
        #    "todavía no"...), descarta las pendientes y el turno sigue
        #    normal para que el Agente re-proponga lo que el usuario pidió.
        try:
            pendientes = await AccionIARepository().list_pendientes_by_diagrama(
                datos.id_diagrama
            )
        except Exception:  # noqa: BLE001 — sin pendientes el turno sigue
            pendientes = []
        if pendientes:
            clasificacion = clasificar_confirmacion(datos.texto_prompt)
            if clasificacion == "CONFIRMACION":
                return await self._aplicar_pendientes_por_texto(
                    usuario_id, datos, pendientes
                )
            if clasificacion == "RECHAZO":
                await self._descartar_pendientes(
                    pendientes,
                    motivo="Descartada por el usuario en el canal",
                )

        # 1. Contexto CU17 (valida diagrama + membresía y arma mensajes).
        turno = await self.gestor.preparar_turno_agente(
            usuario_id,
            datos.id_diagrama,
            datos.texto_prompt,
            seleccion=datos.contexto,
        )
        # 2. Mensaje USUARIO (persistido ANTES del motor; id_proyecto
        #    derivado del diagrama validado por el gestor).
        mensaje_usuario = await self._crear_mensaje(
            usuario_id,
            datos.texto_prompt,
            origen=datos.origen,
            id_proyecto=turno.id_proyecto,
            id_diagrama=datos.id_diagrama,
            rol="USUARIO",
        )
        # 2b. v4.3 FIX del chat grupal: la pregunta del desarrollador TAMBIÉN
        #     se difunde por WS a TODOS los participantes del diagrama (con
        #     id real del MensajeChat y autor). Así los demás la ven en vivo
        #     (el propio autor recibe su mensaje y reemplaza su burbuja
        #     temporal, sin duplicados). No se emite nada por el cliente:
        #     el backend es la única fuente del canal.
        nombre_autor = await _nombre_de_usuario(usuario_id) or "Desarrollador"
        await _difundir_mensaje_canal(
            id_diagrama=datos.id_diagrama,
            mensaje=mensaje_usuario,
            autor=nombre_autor,
        )
        # 3. Derivación al orquestador (import DIFERIDO: llega en la
        #    Tanda 16). El orquestador habla con la cadena, parsea el
        #    JSON y crea las AccionIA PROPUESTA (no toca mensajes_chat).
        from app.services.orquestador_agente_service import (
            OrquestadorAgenteService,
        )

        resultado = await OrquestadorAgenteService().procesar_turno(
            id_usuario=usuario_id,
            id_diagrama=datos.id_diagrama,
            mensajes=turno.mensajes,
            id_mensaje_origen=mensaje_usuario.id,
        )
        # 4. Respuesta ASISTENTE con el modelo que REALMENTE respondió.
        mensaje_asistente = await self._crear_mensaje(
            usuario_id,
            resultado.texto_respuesta,
            origen="TEXTO",
            id_proyecto=turno.id_proyecto,
            id_diagrama=datos.id_diagrama,
            rol="ASISTENTE",
            modelo=resultado.modelo,
        )
        # 4b. v4 FIX del "✓ Aplicado" sin efecto: las AccionIA nacen
        #     ligadas al mensaje USUARIO (id_mensaje_origen), pero el
        #     frontend confirma por el id del mensaje ASISTENTE
        #     (RespuestaIA.id_mensaje). Se revinculan las acciones del
        #     turno al mensaje ASISTENTE: listar y confirmar por ese id
        #     funcionan de punta a punta.
        ids_de_acciones: list = []
        if resultado.acciones_propuestas:
            try:
                ids_de_acciones = [
                    PydanticObjectId(p.id)
                    for p in resultado.acciones_propuestas
                    if getattr(p, "id", None)
                ]
            except Exception as exc:  # noqa: BLE001 — defensa
                logger.warning("Id de acción malformado: %s", exc)
        if ids_de_acciones:
            try:
                await AccionIARepository().revincular_mensaje(
                    ids_de_acciones, mensaje_asistente.id
                )
            except Exception as exc:  # noqa: BLE001 — no romper el turno
                logger.warning(
                    "No se pudo revincular acciones al mensaje %s: %s",
                    mensaje_asistente.id,
                    exc,
                )
        # 5. CANAL GRUPAL (CU16, v2): la respuesta del Agente Dev se
        #    difunde por WS a TODOS los participantes del diagrama (el
        #    autor ya la recibe por REST y la deduplica por id).
        #    v4.4: el payload lleva TAMBIÉN las acciones propuestas (con
        #    sus ids de AccionIA) — así TODOS los miembros ven la tarjeta
        #    "Acciones propuestas" con su botón "Aplicar", no solo el
        #    autor del turno (antes la burbuja del WS llegaba sin
        #    acciones y la respuesta REST era descartada por deduplicar:
        #    el botón desaparecía y nada se aplicaba).
        extra_ws: Optional[dict] = None
        if resultado.acciones_propuestas:
            extra_ws = {
                "tiene_acciones": True,
                "acciones": [
                    {
                        "id": getattr(p, "id", None),
                        "tipo_accion": p.tipo_accion,
                        "payload": p.payload,
                        "descripcion": p.descripcion,
                    }
                    for p in resultado.acciones_propuestas
                ],
            }
        await _difundir_mensaje_canal(
            id_diagrama=datos.id_diagrama,
            mensaje=mensaje_asistente,
            autor=NOMBRE_AGENTE_DEV,
            extra=extra_ws,
        )
        return RespuestaIA(
            id_mensaje=mensaje_asistente.id,
            texto_respuesta=resultado.texto_respuesta,
            acciones_propuestas=list(resultado.acciones_propuestas),
            requiere_confirmacion=resultado.requiere_confirmacion,
        )

    # ==================================================================
    # v4.4 — CONFIRMACIÓN POR TEXTO: aplicar las pendientes al lienzo
    # ==================================================================
    async def _aplicar_pendientes_por_texto(
        self,
        usuario_id: PydanticObjectId,
        datos: PromptIARequest,
        pendientes: list[AccionIA],
    ) -> RespuestaIA:
        """
        El usuario confirmó POR TEXTO ("confirmado", "ok crealo", "dale"…)
        y el diagrama tiene AccionIA PROPUESTA: se aplican AHORA con el
        MISMO ejecutor que usa el botón "Aplicar al diagrama" (validación
        de esquemas + fetch/mutar/save + versiones), y se difunde
        `ai_action_applied` para que TODOS los miembros recarguen el
        lienzo. El turno NO pasa por el LLM: la respuesta es determinista
        y reporta qué se aplicó y qué falló (detalle_resultado).

        Nota de permisos (canal grupal): cualquier miembro EDITOR del
        proyecto puede confirmar propuestas de OTRO (permitir_otro_dueno=True):
        "todos lo ven por algo es chat grupal". La acción de
        GENERAR_CODIGO ajena sigue prohibida (sin diagrama no hay
        membresía que validar).
        """
        from app.services.ejecutor_acciones_service import (
            EjecutorAccionesService,
        )

        diagrama = await self.diagramas.get_by_id(datos.id_diagrama)
        id_proyecto = diagrama.id_proyecto if diagrama else None

        # 1. Mensaje USUARIO persistido + difundido (histórico del canal).
        mensaje_usuario = await self._crear_mensaje(
            usuario_id,
            datos.texto_prompt,
            origen=datos.origen,
            id_proyecto=id_proyecto,
            id_diagrama=datos.id_diagrama,
            rol="USUARIO",
        )
        nombre_autor = await _nombre_de_usuario(usuario_id) or "Desarrollador"
        await _difundir_mensaje_canal(
            id_diagrama=datos.id_diagrama,
            mensaje=mensaje_usuario,
            autor=nombre_autor,
        )

        # 2. Aplicar el lote pendiente en orden cronológico (el más viejo
        #    primero: si propone clase + atributo de esa clase, el orden
        #    importa). Un fallo NO aborta el lote (mismo criterio del
        #    ejecutor: el resultado va por acción).
        ejecutor = EjecutorAccionesService()
        aplicadas: list[AccionIA] = []
        fallos: list[str] = []
        ordenadas = sorted(
            pendientes[:TOPE_APLICACION_POR_TEXTO],
            key=lambda a: a.created_at or a.aplicada_at,
        )
        for accion in ordenadas:
            try:
                resultado = await ejecutor.aplicar_accion(
                    usuario_id,
                    accion.id,
                    permitir_otro_dueno=True,
                )
            except Exception as exc:  # noqa: BLE001 — no abortar el lote
                fallos.append(
                    f"{etiqueta_accion(accion.tipo_accion, accion.payload)}: "
                    f"{exc}"
                )
                continue
            if resultado.estado == "APLICADA":
                aplicadas.append(resultado)
            else:
                fallos.append(
                    f"{etiqueta_accion(resultado.tipo_accion, resultado.payload)}: "
                    f"{resultado.detalle_resultado or 'sin detalle'}"
                )

        # 3. Texto del Agente Dev con el resultado REAL del lienzo.
        partes: list[str] = []
        if aplicadas:
            lista = ", ".join(
                etiqueta_accion(a.tipo_accion, a.payload) for a in aplicadas
            )
            partes.append(
                f"✓ Listo: apliqué {len(aplicadas)} acción(es) al lienzo — "
                f"{lista}."
            )
        elif not fallos:
            partes.append(
                "No había acciones pendientes por aplicar en este diagrama."
            )
        if fallos:
            partes.append(
                "⚠ No se pudieron aplicar "
                f"{len(fallos)} acción(es):\n- " + "\n- ".join(fallos)
            )
        if aplicadas:
            partes.append(
                "Si querés más cambios (por ejemplo conectar la clase nueva "
                "con una relación), pedilo en el canal y la propongo."
            )
        texto = "\n".join(partes)

        # 4. Mensaje ASISTENTE con el resultado + difusión del canal.
        mensaje_asistente = await self._crear_mensaje(
            usuario_id,
            texto,
            origen="TEXTO",
            id_proyecto=id_proyecto,
            id_diagrama=datos.id_diagrama,
            rol="ASISTENTE",
            modelo="ejecutor-devforge",
        )
        await _difundir_mensaje_canal(
            id_diagrama=datos.id_diagrama,
            mensaje=mensaje_asistente,
            autor=NOMBRE_AGENTE_DEV,
            extra={
                "acciones_aplicadas": True,
                "aplicadas": len(aplicadas),
                "fallidas": len(fallos),
            },
        )

        # 5. El lienzo cambió EN EL SERVIDOR → aviso WS para que TODOS
        #    (incluido el autor, que también recarga por REST) vean la
        #    clase/relación nueva de inmediato.
        if aplicadas:
            try:
                await manager.broadcast(
                    str(datos.id_diagrama),
                    build_message(
                        "ai_action_applied",
                        {
                            "id_mensaje": str(mensaje_asistente.id),
                            "aplicadas": len(aplicadas),
                            "origen": "canal",
                        },
                    ),
                )
            except Exception:  # pragma: no cover — nunca romper el turno
                logger.warning(
                    "No se pudo difundir ai_action_applied para %s",
                    datos.id_diagrama,
                )

        return RespuestaIA(
            id_mensaje=mensaje_asistente.id,
            texto_respuesta=texto,
            acciones_propuestas=[
                AccionIAPropuesta(
                    id=str(a.id),
                    tipo_accion=a.tipo_accion,
                    payload=a.payload,
                    descripcion=etiqueta_accion(a.tipo_accion, a.payload),
                )
                for a in aplicadas
            ],
            requiere_confirmacion=False,
            acciones_aplicadas=True,
        )

    async def _descartar_pendientes(
        self,
        pendientes: list[AccionIA],
        *,
        motivo: str,
    ) -> None:
        """Marca PROPUESTA → RECHAZADA (el lienzo no se toca)."""
        repo = AccionIARepository()
        for accion in pendientes[:TOPE_APLICACION_POR_TEXTO]:
            try:
                await repo.marcar_rechazada(accion.id, detalle=motivo)
            except Exception as exc:  # noqa: BLE001 — defensa
                logger.warning(
                    "No se pudo descartar la acción %s: %s", accion.id, exc
                )

    async def _procesar_chat_general(
        self,
        usuario_id: PydanticObjectId,
        datos: PromptIARequest,
    ) -> RespuestaIA:
        """
        Turno de CHAT GENERAL (sin diagrama): el canal habla directo con
        la cadena de proveedores (conmutación por IAIndisponibleError) y
        responde SOLO texto, sin acciones.
        """
        turno = await self.gestor.preparar_turno_chat_general(
            usuario_id, datos.texto_prompt
        )
        mensaje_usuario = await self._crear_mensaje(
            usuario_id,
            datos.texto_prompt,
            origen=datos.origen,
            id_proyecto=None,
            id_diagrama=None,
            rol="USUARIO",
        )
        respuesta = await self._generar_chat_general(turno.mensajes)
        mensaje_asistente = await self._crear_mensaje(
            usuario_id,
            respuesta.texto,
            origen="TEXTO",
            id_proyecto=None,
            id_diagrama=None,
            rol="ASISTENTE",
            modelo=respuesta.modelo,
        )
        return RespuestaIA(
            id_mensaje=mensaje_asistente.id,
            texto_respuesta=respuesta.texto,
            acciones_propuestas=[],
            requiere_confirmacion=False,
        )

    async def _generar_chat_general(
        self,
        mensajes: List[dict],
    ) -> RespuestaProveedorIA:
        """
        Conmutación del chat general: recorre la cadena y usa el primer
        proveedor que responda (mismo contrato que ServicioEmbeddings).
        IAIndisponibleError conmuta; ErrorIA NO (responder mal no se
        arregla cambiando de motor) y se propaga.
        """
        cadena = self._cadena_inyectada or construir_cadena()
        ultimo_error: Optional[Exception] = None
        for proveedor in cadena:
            try:
                return await proveedor.generar_chat(
                    mensajes,
                    modelo=proveedor.modelo_para("guia"),
                )
            except IAIndisponibleError as exc:
                ultimo_error = exc  # conmutar: intentar el siguiente
                continue
        raise ultimo_error or IAIndisponibleError(
            "Ningún proveedor IA respondió para el chat general"
        )

    async def _require_miembro_lectura(
        self,
        proyecto_id: PydanticObjectId,
        usuario_id: PydanticObjectId,
    ) -> None:
        """Membresía mínima (lectura) para ver el chat del diagrama."""
        miembro = await self.miembros.get_by_proyecto_usuario(
            proyecto_id, usuario_id
        )
        if miembro is None:
            # 404 genérico para no revelar proyectos ajenos (mismo
            # criterio que diagrama_service).
            raise NotFoundError("Recurso no encontrado")

    async def _crear_mensaje(
        self,
        usuario_id: PydanticObjectId,
        contenido: str,
        *,
        origen: str,
        id_proyecto: Optional[PydanticObjectId],
        id_diagrama: Optional[PydanticObjectId],
        rol: str,
        modelo: Optional[str] = None,
    ) -> MensajeChat:
        """Única puerta de escritura de la conversación (mensajes_chat)."""
        mensaje = MensajeChat(
            id_usuario=usuario_id,
            id_proyecto=id_proyecto,
            id_diagrama=id_diagrama,
            rol=rol,
            contenido=contenido,
            origen=origen,
            modelo=modelo,
        )
        return await self.mensajes.create(mensaje)


# ======================================================================
# Difusión WS del canal grupal (CU16, v2)
# ======================================================================
async def _difundir_mensaje_canal(
    *,
    id_diagrama: PydanticObjectId,
    mensaje: MensajeChat,
    autor: str,
    extra: Optional[dict] = None,
) -> None:
    """
    Difunde un mensaje ya persistido (USUARIO o ASISTENTE) a la sala WS
    del diagrama (evento chat_message_created, SIN sender: así lo recibe
    también el autor del turno, que en el cliente reemplaza su burbuja
    temporal por la real o la deduplica por id).

    v4.4: `extra` agrega claves al payload ("acciones": propuestas con id
    de AccionIA, "tiene_acciones", "acciones_aplicadas", "aplicadas"…)
    para que TODOS los miembros vean la tarjeta de acciones y su botón
    "Aplicar al diagrama", no solo el autor del turno.

    Si la difusión falla NO rompe el turno del chat — el resto de
    participantes verá el mensaje al recargar el historial.
    """
    payload = {
        "id": str(mensaje.id),
        "rol": mensaje.rol,
        "contenido": mensaje.contenido,
        "origen": mensaje.origen,
        "modelo": mensaje.modelo,
        "autor": autor,
        "id_usuario": str(mensaje.id_usuario),
        "created_at": mensaje.created_at.isoformat()
        if mensaje.created_at
        else None,
    }
    if extra:
        payload.update(extra)
    try:
        await manager.broadcast(
            str(id_diagrama),
            build_message("chat_message_created", payload),
        )
    except Exception:  # pragma: no cover — nunca romper el turno por WS
        logger.warning(
            "No se pudo difundir el mensaje del canal para el diagrama %s",
            id_diagrama,
        )