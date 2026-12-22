# app/ia/confirmaciones.py
"""
Clasificador de CONFIRMACIÓN POR TEXTO del canal grupal — v4.4 (CU16/CU18).

Problema que resuelve (reporte del usuario, caso "Horario"):
    Usuario: "crea clase horario"      → el Agente propone (AccionIA PROPUESTA)
    Usuario: "ok crealo"               → el Agente re-propone (y nada se dibuja)
    Usuario: "confirmado"              → el Agente re-propone OTRA vez...
    ... bucle infinito: la única puerta al lienzo era el botón
    "Aplicar al diagrama" (POST /ia/acciones/confirmar por ids), y el
    usuario confirmaba escribiendo TEXTO, no pulsando el botón.

Solución: cuando el usuario confirma POR TEXTO y el diagrama tiene
acciones PROPUESTA pendientes, el CANAL (canal_service) las APLICA
directamente con el EjecutorAccionesService — sin llamar al LLM (rápido,
determinista y sin más prosa falsa de "aplico..."). Si el texto es un
rechazo ("no", "todavía no", "cancela"), las pendientes se DESCARTAN y el
turno sigue normal (la IA re-propone lo que el usuario sí pidió).

Diseño:
- Funciones PURAS, sin Mongo ni HTTP: trivial de probar (el arnés puede
  llamarlas sin base de datos).
- Errar hacia "OTRO": SOLO textos inequívocos y cortos se clasifican como
  confirmación. Cualquier duda cae al turno normal del LLM (comportamiento
  v4.3), que es el caso seguro: peor consecuencia es que el Agente vuelva a
  proponer — nunca aplica algo que el usuario no pidió.
- "no solo crea la clase" empieza con "no" → RECHAZO (el usuario está
  corrigiendo la propuesta): se descartan las pendientes y el LLM lee la
  instrucción completa ("solo crea la clase") y re-propone bien.
- Normalización: minúsculas, sin tildes (NFD), sin puntuación (los signos
  van a espacio) y espacios colapsados: "¡Confirmado!" == "confirmado".

Salidas de `clasificar_confirmacion(texto)`:
- "CONFIRMACION" → aplicar las acciones pendientes del diagrama.
- "RECHAZO"      → descartar las pendientes y seguir al turno del LLM.
- "OTRO"         → turno normal del LLM (no toca pendientes).
"""

import re
import unicodedata

# ======================================================================
# Vocabulario (TODO en forma normalizada: minúsculas y SIN tildes)
# ======================================================================

# Palabra INICIAL que marca rechazo/corrección ("no...", "todavía no...",
# "espera...", "cancela..."): nunca es confirmación. SOLO negaciones
# claras: "para la clase X agrega..." o "mejor lo hago yo" NO van acá
# (esas van al LLM y NO deben descartar propuestas pendientes).
_NEGACION_INICIO: frozenset = frozenset({
    "no",
    "nop",
    "todavia",
    "aun",
    "nunca",
    "jamas",
    "espera",
    "esperate",
    "cancela",
    "cancelar",
    "cancelalo",
    "detene",
    "detente",
    "detener",
    "olvida",
    "olvidalo",
    "deja",
    "dejalo",
})

# Textos que COMPLETOS son rechazo explícito.
_RECHAZOS_EXACTOS: frozenset = frozenset({
    "no",
    "nop",
    "no lo hagas",
    "no hagas nada",
    "no lo apliques",
    "no lo aplique",
    "no apliques nada",
    "no creo",
    "mejor no",
    "todavia no",
    "aun no",
    "cancela todo",
    "cancelalo",
    "cancela las acciones",
    "olvidalo",
    "dejalo asi",
    "detente",
    "espera",
})

# Textos COMPLETOS que son confirmación inequívoca (una palabra o frase
# corta de acuerdo). Cualquier texto más largo cae al LLM.
_CONFIRMACIONES_EXACTAS: frozenset = frozenset({
    "ok",
    "okey",
    "si",
    "sip",
    "sisas",
    "dale",
    "dale ya",
    "ya dale",
    "va",
    "vamos",
    "venga",
    "perfecto",
    "perfecta",
    "genial",
    "excelente",
    "bien",
    "bueno",
    "listo",
    "listo dale",
    "confirmado",
    "confirmada",
    "confirmo",
    "confirmar",
    "confirmale",
    "acepto",
    "aceptado",
    "aprobado",
    "apruebo",
    "aplica",
    "aplicalo",
    "aplicar",
    "aplicale",
    "aplicatelo",
    "aplicalo al lienzo",
    "aplicalo al diagrama",
    "aplicalo en el diagrama",
    "dibujalo en el lienzo",
    "hazlo",
    "hacelo",
    "adelante",
    "procede",
    "proceder",
    "ejecuta",
    "ejecutalo",
    "ejecutar",
    "de acuerdo",
    "esta bien",
    "esta bueno",
    "todo bien",
    "de una",
    "de una vez",
    "crealo",
    "creelo",
    "creala",
    "crearla",
    "crearlo",
    "dibujalo",
    "dibujala",
    "metelo",
    "ponelo",
    "pintalo",
    "agregalo",
    "agregarlo",
    "hazme el cambio",
    "hace el cambio",
    "aplica el cambio",
    "aplicar el cambio",
    "aplica los cambios",
    "aplicar los cambios",
    "por supuesto",
    "claro",
    "obvio",
    "obviamente",
    "seguro",
    "afirmativo",
    "correcto",
    "exacto",
    "asi es",
    "hecho",
})

# Palabras de RELLENO inicial ("ok crealo" → relleno "ok" + núcleo
# "crealo"). Se recortan del INICIO tantas veces como aparezcan.
_RELLENO_INICIO: frozenset = frozenset({
    "ok",
    "okey",
    "si",
    "sip",
    "ya",
    "va",
    "dale",
    "vamos",
    "bueno",
    "perfecto",
    "perfecta",
    "listo",
    "genial",
    "excelente",
    "claro",
    "obvio",
    "seguro",
    "entonces",
    "che",
    "venga",
    "bien",
    "de",
    "acuerdo",
    "una",
    "vez",
})

# Núcleos de confirmación: lo que queda tras recortar relleno y AÚN así
# es una orden de aplicar ("ok crealo" → "crealo"; "dale aplicalo" →
# "aplicalo"; "de acuerdo crealo" → "crealo").
_CONFIRMACIONES_NUCLEO: frozenset = frozenset({
    "confirmado",
    "confirmada",
    "confirmo",
    "confirmalo",
    "confirmale",
    "confirmar",
    "aplica",
    "aplicalo",
    "aplicar",
    "aplicale",
    "aplicatelo",
    "aplicalo al lienzo",
    "aplicalo al diagrama",
    "aplicalo en el diagrama",
    "crealo",
    "creelo",
    "creala",
    "crearla",
    "crearlo",
    "hazlo",
    "hacelo",
    "adelante",
    "procede",
    "proceder",
    "ejecuta",
    "ejecutalo",
    "ejecutar",
    "dibujalo",
    "dibujala",
    "dibujalo en el lienzo",
    "metelo",
    "ponelo",
    "pintalo",
    "agregalo",
    "agregarlo",
    "hazme el cambio",
    "hace el cambio",
    "aplica el cambio",
    "aplica los cambios",
    "de acuerdo",
    "esta bien",
    "todo bien",
    "de una",
    "de una vez",
})

_RE_NO_PALABRA = re.compile(r"[^a-z0-9n\s]+")


# ======================================================================
# Normalización
# ======================================================================
def normalizar_texto(texto: str) -> str:
    """
    Minúsculas + sin tildes (NFD) + puntuación a espacio + espacios
    colapsados. "¡Confirmado!" → "confirmado"; "sí crealo" → "si crealo".
    """
    if not texto:
        return ""
    limpio = unicodedata.normalize("NFD", texto)
    limpio = "".join(c for c in limpio if unicodedata.category(c) != "Mn")
    limpio = limpio.lower().strip()
    limpio = _RE_NO_PALABRA.sub(" ", limpio)
    return " ".join(limpio.split())


# ======================================================================
# Clasificador
# ======================================================================
def clasificar_confirmacion(texto: str) -> str:
    """
    Clasifica el texto del usuario del canal: "CONFIRMACION", "RECHAZO" o
    "OTRO" (ver docstring del módulo). Conservador: ante cualquier duda
    responde "OTRO" y el turno lo resuelve el LLM como siempre.
    """
    t = normalizar_texto(texto)
    if not t:
        return "OTRO"

    palabras = t.split()

    # 1) Rechazo explícito (frase completa).
    if t in _RECHAZOS_EXACTOS:
        return "RECHAZO"

    # 2) Negación al inicio ("no solo crea la clase", "todavía no lo veo"):
    #    el usuario está corrigiendo/rechazando, NUNCA es confirmación.
    if palabras[0] in _NEGACION_INICIO:
        return "RECHAZO"

    # 3) Confirmación inequívoca (texto completo).
    if t in _CONFIRMACIONES_EXACTAS:
        return "CONFIRMACION"

    # 4) Núcleo tras relleno ("ok crealo" → "crealo").
    resto = list(palabras)
    while resto and resto[0] in _RELLENO_INICIO:
        resto.pop(0)
    if resto:
        nucleo = " ".join(resto)
        if nucleo in _CONFIRMACIONES_NUCLEO:
            return "CONFIRMACION"

    # 5) Todo lo demás (instrucciones nuevas, preguntas, frases largas) →
    #    turno normal del LLM.
    return "OTRO"


# ======================================================================
# Etiquetas legibles (para el mensaje "✓ aplicadas ...")
# ======================================================================
def etiqueta_accion(tipo_accion: str, payload: dict) -> str:
    """
    Etiqueta corta de una acción para el resumen del chat:
    CREAR_CLASE + {"nombre": "Horario"} → "CREAR_CLASE Horario".
    """
    datos = payload or {}
    if tipo_accion == "CREAR_CLASE":
        nombre = str(datos.get("nombre") or "").strip()
        return f"CREAR_CLASE «{nombre}»" if nombre else "CREAR_CLASE"
    if tipo_accion in ("MODIFICAR_CLASE", "ELIMINAR_CLASE"):
        nombre = str(datos.get("nombre") or "").strip()
        idc = str(datos.get("id_clase") or "").strip()
        objetivo = f"«{nombre}»" if nombre else (idc[:8] + "…" if idc else "")
        return f"{tipo_accion} {objetivo}".strip()
    if tipo_accion in ("AGREGAR_ATRIBUTO",):
        nombre = str(datos.get("nombre") or "").strip()
        return f"AGREGAR_ATRIBUTO {nombre}".strip()
    if tipo_accion == "CREAR_RELACION":
        nombre = str(datos.get("nombre_asociacion") or "").strip()
        return f"CREAR_RELACION «{nombre}»" if nombre else "CREAR_RELACION"
    return tipo_accion
