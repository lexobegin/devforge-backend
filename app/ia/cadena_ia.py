"""DevForge v4 - Ejecucion robusta de la cadena de proveedores de IA.

Igual que la version de la v3, pero ademas AGREGA al final de la cadena los
proveedores de nube compatibles con OpenAI detectados en el .env
(ModelScope y/o Groq; ver app/ia/proveedores_compat.py). Asi, aunque Ollama
este apagado o el proveedor principal falle, siempre hay respaldo.

No hay que cambiar nada mas en el codigo: si el orquestador ya delega en
llamar_cadena_ia() (integracion hecha en la v3), este archivo se aplica solo
con copiarlo encima del anterior.
"""
import logging

from app.ia.llm_provider import IAIndisponibleError
from app.ia.proveedores_compat import crear_proveedores_compat

logger = logging.getLogger("devforge")

# Nombres posibles del atributo del orquestador que guarda la lista de proveedores
NOMBRES_DE_CADENA = ("_cadena", "_proveedores", "proveedores", "cadena")


def obtener_cadena(orquestador):
    for atributo in NOMBRES_DE_CADENA:
        valor = getattr(orquestador, atributo, None)
        if isinstance(valor, (list, tuple)) and valor:
            return list(valor)
    raise IAIndisponibleError(
        "No se encontro la cadena de proveedores de IA en el orquestador. "
        "Agregue el nombre del atributo correcto a NOMBRES_DE_CADENA en "
        "app/ia/cadena_ia.py (mire el bucle 'for' del metodo original)."
    )


def _con_proveedores_de_nube(cadena):
    """v4: añade ModelScope/Groq del .env al final si no estan ya en la cadena."""
    nombres = {getattr(p, "nombre", type(p).__name__) for p in cadena}
    for proveedor in crear_proveedores_compat():
        if proveedor.nombre not in nombres:
            cadena.append(proveedor)
    return cadena


async def llamar_cadena_ia(orquestador, mensajes):
    ultimo_error = None
    intentos = []

    for proveedor in _con_proveedores_de_nube(obtener_cadena(orquestador)):
        nombre = getattr(proveedor, "nombre", None) or type(proveedor).__name__

        verifica = getattr(proveedor, "esta_configurado", None)
        if callable(verifica) and not verifica():
            logger.warning("IA: proveedor '%s' omitido (no configurado; revise el .env)", nombre)
            intentos.append(f"{nombre}: no configurado")
            continue

        try:
            logger.info("IA: intentando con el proveedor '%s'", nombre)
            return await proveedor.generar_chat(mensajes)
        except IAIndisponibleError as error:
            logger.warning("IA: proveedor '%s' indisponible: %s", nombre, error)
            intentos.append(f"{nombre}: {error}")
            ultimo_error = error
        except Exception as error:
            logger.warning("IA: proveedor '%s' fallo: %s", nombre, error)
            intentos.append(f"{nombre}: {type(error).__name__}: {error}")
            ultimo_error = error

    detalle = "; ".join(intentos) if intentos else "la cadena de proveedores esta vacia"
    raise IAIndisponibleError(
        "Ningún proveedor IA respondió para el Agente Dev. "
        f"Intentos: [{detalle}]. "
        "Revise el .env del backend: motor local activo (Ollama con su modelo cargado) y "
        "respaldos de nube (OPENAI_COMPAT_BASE_URL + OPENAI_COMPAT_API_KEY, "
        "GROQ_API_KEY o GEMINI_API_KEY)."
    ) from ultimo_error
