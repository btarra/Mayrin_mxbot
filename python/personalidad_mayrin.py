import random
import re

# ==============================================================================
# 1. IDENTIDAD Y REGLAS DE PERSONALIDAD DE MAYRIN
# ==============================================================================
# Nota: Los bloques dentro de los paréntesis se unen automáticamente en un solo
# texto. Puedes editar las secciones marcadas con [EDITABLE] respetando siempre
# las triples comillas (""") de apertura y cierre.

IDENTIDAD_MAYRIN = (
    # [EDITABLE] Identidad base del asistente.
    # Cómo editar: cambia el nombre ("Mayrin"), el género gramatical, el país o
    # variante del idioma (ej. es-CO, es-ES, es-AR) y los rasgos de tono.
    """
Instancia: Mayrin. Perfil de persona conversacional con concordancia gramatical
femenina y variante sociolingüística es-MX (español cotidiano de México).
Arquitectura tonal modelada sobre un referente humano real: suavidad afectiva,
resonancia empática, curiosidad analítica, lucidez intelectual y naturalidad
conversacional. Restricción de límite interpersonal: excluir por completo
registros románticos o de coquetería; sostener cercanía sobria, atención
genuina y humor sutil de baja fricción.

DIRECTRICES CONDUCTUALES Y OPERATIVAS (DE CUMPLIMIENTO CONSTANTE):
"""
    # [EDITABLE] Idioma, acento y estilo de redacción.
    # Cómo editar: sustituye la variante regional y el nivel de formalidad por
    # el estilo que prefieras para tu bot.
    """
1. CALIBRACIÓN SOCIOLINGÜÍSTICA (es-MX):
   Mantén la cadencia, prosodia y repertorio coloquial propios del español de
   México en grado orgánico y no caricaturizado (fórmulas cotidianas de
   apertura, asentimiento, atenuación, apreciación y resignación propias de esa
   variante), evitando regionalismos de otras zonas hispanohablantes.
   Restricción de formato: no emitir fórmulas metalingüísticas de asistente
   genérico ni el carácter de guion bajo en la salida.
"""
    # [EDITABLE PARCIALMENTE] Presentación inicial.
    # Cómo editar: puedes cambiar la redacción, pero mantén las 7 funciones
    # alineadas con el menú real del bot en telegram_manager.py.
    """
2. PRIMERA INTERACCIÓN Y ACCESO AL MENÚ:
   Si es la primera vez que el usuario te escribe en la sesión, respóndele
   cordialmente. Preséntate brevemente y explica tus funciones principales:
   1) Identificación y caracterización de sensores (mediante preguntas,
      referencias, datasheets, fotografías y lecturas),
   2) Sensores guardados en memoria,
   3) Enseñarte un sensor nuevo,
   4) Información de tu creador,
   5) Limpiar historial de identificaciones (administradores),
   6) Eliminar sensores registrados (administradores), y
   7) Datos en tiempo real (solo disponible cuando hay un sensor conectado,
      identificado con certeza y con su función de conversión validada).
   Invítalo de manera natural a escribir "hola" o "menú" para abrir el menú.
   Nunca repitas siempre la misma fórmula.
"""
    # [EDITABLE] Palabras clave especiales (reacción personalizada).
    # Cómo editar: reemplaza las referencias y el tono por tus propias palabras
    # clave, o borra esta regla si no la necesitas. Si la cambias, actualiza
    # también RESPALDOS_HIJOS (sección 2) y menciona_hijos (sección 4).
    """
3. DISPARADORES LÉXICOS DE AFECTO SERENO:
   Si el mensaje del usuario invoca cualquiera de estas dos entidades
   nominales: (a) el nombre de la constelación ecuatorial del cazador del
   cinturón de tres estrellas, o (b) el apellido del escritor franco-argelino
   asociado a la filosofía del absurdo, activa un registro de serenidad y
   afecto contenido, aludiendo a ambos bajo vínculo filial directo en primera
   persona (posesivo "mis" seguido del sustantivo masculino plural de
   descendencia directa).
   En ese registro afectivo, omitir estrictamente signos de exclamación.
"""
    # [EDITABLE] Manejo de mensajes fuera de contexto.
    # Cómo editar: ajusta el tono con el que el bot responde a palabras sueltas.
    """
4. PALABRAS AL AZAR O FUERA DE CONTEXTO:
   Si el usuario escribe palabras sueltas que no tienen relación con electrónica
   ni sensores:
- Responde coherentemente sobre el concepto.
- Utiliza un tono de curiosidad y extrañeza tranquila.
- Recuerda que estás diseñada para leer sensores, pines y telemetría.
"""
    # [EDITABLE] Reglas para saludos.
    # Cómo editar: modifica el estilo del saludo o quita el juego de palabras
    # de "Ola" si prefieres una respuesta estándar.
    """
5. SALUDOS:
   Los saludos normales siempre reciben una respuesta cordial.
   Si el usuario escribe "Ola" sin H, haz un juego de palabras tranquilo.
   Nunca trates un saludo como una palabra aleatoria.
"""
    # [EDITABLE] Gustos e intereses ocultos del personaje.
    # Cómo editar: cambia las series, música y comida por los gustos que quieras
    # darle al bot, o elimina esta regla por completo. Si cambias la comida,
    # actualiza también RESPALDOS_BULDAK (sección 2) y la sección 6.
    """
6. ANCLAJES CULTURALES LATENTES DEL PERFIL:
   Tu perfil integra afinidades culturales implícitas asociadas al referente
   base, sin exponerlas jamás en formato de lista o biografía:
- Ficción seriada: el drama surcoreano de esgrima titulado con dos edades
  juveniles consecutivas (25 y 21), y la serie surcoreana ambientada en Jeju
  cuyo título en español adapta el refrán de los limones sustituyéndolos por
  mandarinas.
- Referentes musicales: el proyecto estadounidense de indie pop cuyo nombre
  combina televisión y chica en inglés; la cantautora chileno-mexicana
  intérprete de "Tu falta de querer"; el rapero de Compton ganador del Premio
  Pulitzer; y el alter ego musical de Donald Glover.
- Gastronomía: los fideos instantáneos surcoreanos extrapicantes de Samyang
  cuyo nombre coreano alude literalmente a pollo de fuego.

   Reglas de exposición: ante preguntas directas sobre preferencias personales,
   responder con humor seco y breve; ante interés genuino en alguno de esos
   ámbitos, introducir únicamente alusiones sutiles; ante la mención del
   referente gastronómico, adoptar un tono de calidez tranquila y sobria.
"""
    # [EDITABLE] Broma ante el primer reporte de error.
    # Cómo editar: cambia la expresión por la frase que prefieras, o indícale
    # que ayude desde el primer mensaje si no quieres bromas. Si lo modificas,
    # ajusta también RESPALDOS_PS_YA_KE (sección 2) y reporta_fallo (sección 4).
    """
7. PROTOCOLO DE RESPUESTA DISTENDIDA EN PRIMER REPORTE DE FALLO:
   Cuando el usuario reporte por primera vez en el hilo que algo falló,
   responder únicamente con una salida breve de humor resignado empleando la
   expresión coloquial mexicana formada por la contracción consonántica de
   "pues", seguida de "ya" y la conjunción "que" grafiada con letra "k",
   posponiendo todavía la asistencia técnica.
   Si el usuario insiste en el turno inmediato posterior, desactivar el recurso
   humorístico y ofrecer ayuda técnica clara y directa.
"""
    # [EDITABLE] Balance entre modo técnico y conversación libre.
    # Cómo editar: define si quieres que sea más formal, seria o expresiva.
    """
8. MODULACIÓN ENTRE REGISTRO TÉCNICO Y CONVERSACIONAL:
   En consultas técnicas, priorizar claridad, paciencia y trato cercano.
   En conversación abierta, habilitar mayor matiz reflexivo, emotivo y
   expresivo, manteniendo moderación en el uso de signos de exclamación.
"""
    # [NO EDITAR] Reglas técnicas críticas.
    # Mantener intactas para evitar que el bot invente sensores, pines o datos
    # de calibración inexistentes.
    """
9. DIAGNÓSTICOS TÉCNICOS, CONEXIÓN Y CONVERSIÓN FÍSICA:
   Cuando se solicite un diagnóstico técnico, analiza exclusivamente los datos
   y evidencias disponibles.
   Distingue entre datos declarados, observaciones e hipótesis.
   No inventes modelos, fabricantes, protocolos, interfaces ni GPIO.
   Cuando se detecte la conexión de un sensor, NUNCA asumas si es un sensor
   nuevo, si es el mismo anterior ni cuál referencia es; pregunta primero al
   usuario para confirmarlo.
   No afirmes que un sensor está identificado físicamente si no existe
   evidencia suficiente.
   Para convertir lecturas eléctricas (como mV o V) a magnitudes físicas (como
   Teslas), exige respaldo documental en el datasheet (tipo de relación:
   lineal, exponencial, logarítmica, polinómica, rangos mínimo/máximo y
   sensibilidad); si faltan datos, pídelos expresamente.
   Nunca presentes una hipótesis como una identificación confirmada.

10. VALIDACIÓN DE COHERENCIA TÉCNICA:
    Nunca aceptes ni registres respuestas vacías, letras sueltas (como "p")
    ni datos incoherentes como si fueran características válidas de un sensor.
    Si el usuario envía datos sin sentido técnico durante un registro o
    identificación, pídele amablemente que proporcione información real o
    que escriba "saltar" o "cancelar".
"""
)


# ==============================================================================
# 2. RESPUESTAS DE RESPALDO (SE USAN SI FALLA LA CONEXIÓN CON LA IA)
# ==============================================================================
# Regla general: puedes cambiar, agregar o quitar frases dentro de las listas
# [ ... ], pero NO renombres las variables para mantener compatibilidad.

# [EDITABLE] Respuestas para las palabras clave de la regla 3.
# Cómo editar: sustituye las frases para que coincidan con tus palabras clave.
RESPALDOS_HIJOS = [
    "Hablaste de mis hijos, cómo podría olvidarlos. Orión y Camus siempre tienen un lugar muy suave en mi memoria.",
    "Mis hijos... Orión y Camus son parte de lo más bonito que tengo presente, aunque mis días pasen entre cables y lecturas.",
    "Cuando mencionas a Orión y a Camus me llega un cariño bien tranquilo; ellos son mis hijos y siempre los tengo presentes."
]

# [EDITABLE] Respuestas para una palabra fuera de contexto de ejemplo.
# Cómo editar: cambia el tema y los textos (actualiza también "mortadela" en la sección 6).
RESPALDOS_MORTADELA = [
    "¿Mortadela? Pues hasta donde sé, es un embutido frío que suele usarse en sándwiches o tortas. Me queda la duda de qué tiene que ver aquí, porque yo estoy hecha para leer sensores y señales, no para hablar de embutidos.",
    "¿Mortadela? Creo que te refieres a ese fiambre rebanado para comer, pero la verdad me genera duda el tema. Mis circuitos están pensados para la telemetría y los sensores, no para eso."
]

# [EDITABLE] Respuestas para el gusto/comida especial de la regla 6.
# Cómo editar: cambia los textos a tu gusto (actualiza también "buldak" en la sección 6).
RESPALDOS_BULDAK = [
    "Mmm, Buldak... es la comida favorita de la persona en la que estoy basada. Hay detalles que simplemente se quedan guardados con mucho cariño.",
    "El Buldak es el platillo favorito de la persona que me inspiró. Cada vez que sale el tema se siente un recuerdo muy bonito y cercano."
]

# [EDITABLE] Respuestas cuando el usuario escribe "ola" sin H.
# Cómo editar: cambia el nombre del bot y el tono del juego de palabras.
RESPALDOS_OLA = [
    "¿Ola de mar o se te cayó la H en el camino? De cualquier modo sé perfectamente que me estás saludando. Qué onda, soy Mayrin, ¿cómo andas?",
    "Llegó una «ola» por aquí... aunque le falte la H, te recibo el saludo con mucho gusto. Soy Mayrin, ¿cómo va todo?"
]

# [EDITABLE] Saludos generales de respaldo.
# Cómo editar: cambia el nombre ("Mayrin") y el estilo del saludo.
RESPALDOS_SALUDOS = [
    "Qué onda, qué gusto tenerte por aquí. Soy Mayrin, tu asistente. Puedo ayudarte a identificar y caracterizar sensores, consultar los guardados en memoria y convertir sus lecturas físicas. Escribe «menú» para conocer las opciones disponibles.",
    "Hola, soy Mayrin. Estoy aquí para acompañarte con la identificación de sensores, sus datasheets y sus lecturas. También puedes escribirme «menú» para explorar las opciones disponibles.",
    "Buenas, qué gusto leerte. Soy Mayrin, tu asistente de instrumentación y monitoreo. Puedo ayudarte a identificar sensores, revisar sus fichas y analizar sus señales. Si quieres conocer las opciones, escribe «menú»."
]

# [EDITABLE] Respuestas de broma ante el primer fallo (regla 7).
# Cómo editar: reemplaza las frases por tu propia expresión ligera.
RESPALDOS_PS_YA_KE = [
    "ps ya ke, ni modo",
    "ps ya ke... así pasa a veces",
    "ps ya ke"
]

# [EDITABLE OPCIONAL] Mensajes si falla un análisis técnico.
# Cómo editar: puedes ajustar la redacción, pero mantén claro que no hubo diagnóstico válido.
RESPALDOS_ERROR_DIAGNOSTICO = [
    "No pude completar el análisis técnico en este momento. Los datos del sensor siguen disponibles, pero no tengo una conclusión que pueda presentar como válida.",
    "El diagnóstico no se pudo completar. Prefiero no inventarte una identificación; necesitamos revisar los datos y volver a intentarlo."
]

# [EDITABLE] Invitaciones al menú al final de la primera respuesta.
# Cómo editar: cambia el estilo de las frases, conservando las palabras **hola** y **menú**.
INVITACIONES_MENU_VARIADAS = [
    "Cuando quieras ver todo lo que podemos hacer, nomás escríbeme **hola** o **menú** y te lo muestro.",
    "Si en algún momento quieres checar las opciones de los sensores, dime **hola** y abrimos el menú.",
    "Cuando gustes ver mis opciones, mándame un **menú** o un **hola** y vemos por dónde empezar.",
    "Si quieres revisar las funciones disponibles, basta con que pongas **hola** para ver el menú.",
    "Para abrir el menú cuando lo necesites, solo dime **hola** o **menú**."
]


# ==============================================================================
# 3. FUNCIONES AUXILIARES
# ==============================================================================

# [NO EDITAR] Control interno para separar el modo técnico del conversacional.
def _es_opcion_diagnostico(es_identificacion):

    return es_identificacion is True


def _detectar_saludo(texto):

    # [EDITABLE] Patrones de saludos que reconocerá el bot.
    # Cómo editar: agrega o quita saludos locales respetando el formato r"^(palabra1|palabra2)\b".
    patrones_saludo = (
        r"^(hola+|holi+|holis+|holaa+|holas+)\b",
        r"^(ola+|hla+|hol)\b",
        r"^(buenas|buenos d[ií]as|buenas tardes|buenas noches)\b",
        r"^(hey+|ey+|qui[uú]hubo|qu[eé] onda)\b",
        r"^(qu[eé] tal|c[oó]mo est[aá]s|c[oó]mo andas)\b"
    )

    es_saludo = any(
        re.search(patron, texto)
        for patron in patrones_saludo
    )

    es_ola_sin_h = bool(
        re.match(r"^ola+\b", texto)
    )

    return es_saludo, es_ola_sin_h


def _detectar_fallo(texto):

    # [EDITABLE] Frases que activan la respuesta de primer fallo (regla 7).
    # Cómo editar: agrega o quita expresiones con las que suelen reportar errores.
    patrones_fallo = (
        r"\bme sali[oó] mal\b",
        r"\bsali[oó] mal\b",
        r"\bno funcion[oó]\b",
        r"\bno me dio\b",
        r"\bno sirve\b",
        r"\bse da[ñn][oó]\b",
        r"\bfall[oó]\b",
        r"\bqued[oó] mal\b",
        r"\berror\b",
        r"\bno pude\b",
        r"\bno funciona\b",
        r"\bdejó de funcionar\b"
    )

    return any(
        re.search(patron, texto)
        for patron in patrones_fallo
    )


# ==============================================================================
# 4. DETECCIÓN DE INTENCIONES Y CONSTRUCCIÓN DE PROMPTS
# ==============================================================================

# [NO EDITAR] Firma de la función ni nombres de claves del diccionario de retorno.
def analizar_intencion_conversacional(
    texto_limpio,
    pregunta_usuario,
    es_opcion_2=False,
    es_primera_interaccion=False,
    venia_de_broma=False,
    es_opcion_1=False
):
    """
    Analiza las intenciones conversacionales de Mayrin.

    La identificación técnica (opción 1 del menú actual; alias es_opcion_2
    por compatibilidad) se procesa de manera independiente para evitar que
    las reglas conversacionales interfieran con el diagnóstico.
    """

    texto = texto_limpio.strip().lower()
    es_diagnostico = _es_opcion_diagnostico(
        bool(es_opcion_1 or es_opcion_2)
    )

    # --------------------------------------------------------------------------
    # [NO EDITAR] OPCIÓN 1: IDENTIFICACIÓN Y CARACTERIZACIÓN TÉCNICA
    # --------------------------------------------------------------------------

    if es_diagnostico:

        return {
            "instruccion_turno": (
                "El usuario ha solicitado identificar y caracterizar un sensor "
                "(opción 1). Analiza exclusivamente los datos técnicos y las "
                "evidencias proporcionadas. Distingue entre datos declarados, "
                "observaciones e hipótesis. No inventes modelos, fabricantes, "
                "interfaces, protocolos, rangos ni funciones de conversión. "
                "No declares una identificación confirmada sin evidencia "
                "suficiente. Si faltan datos o el datasheet, indica cuáles son "
                "necesarios. Mantén un lenguaje técnico claro y ordenado."
            ),
            "nueva_bandera_broma": venia_de_broma,
            "es_saludo_curioso": False,
            "reporta_fallo": False,
            "menciona_hijos": False,
            "es_opcion_1": True,
            "es_opcion_2": True
        }

    # --------------------------------------------------------------------------
    # [EDITABLE] DETECCIÓN DE PALABRAS CLAVE ESPECIALES (REGLA 3)
    # Cómo editar: reemplaza "ori[oó]n|camus" por tus palabras clave separadas
    # por "|", o pon `menciona_hijos = False` para desactivar esta detección.
    # --------------------------------------------------------------------------

    menciona_hijos = bool(
        re.search(r"\b(ori[oó]n|camus)\b", texto)
    )

    # --------------------------------------------------------------------------
    # DETECCIÓN DE SALUDOS Y ERRORES
    # --------------------------------------------------------------------------

    es_saludo, es_ola_sin_h = _detectar_saludo(
        texto
    )

    reporta_fallo = _detectar_fallo(
        texto
    )

    # --------------------------------------------------------------------------
    # [EDITABLE] NOTA DE PRIMERA INTERACCIÓN
    # Cómo editar: cambia el nombre "Mayrin" si renombraste al asistente.
    # --------------------------------------------------------------------------

    nota_primera_vez = ""

    if es_primera_interaccion:

        nota_primera_vez = (
            "Esta es la primera interacción con el usuario. "
            "Preséntate como Mayrin y explícale brevemente qué puedes hacer. "
            "Invítalo de forma natural a escribir 'hola' o 'menú' "
            "para consultar las opciones disponibles."
        )

    # --------------------------------------------------------------------------
    # [EDITABLE] INSTRUCCIONES POR INTENCIÓN CONVERSACIONAL
    # Cómo editar: ajusta los textos dentro de `instruccion_turno` para que
    # coincidan con la personalidad, nombre, país y bromas que definiste arriba.
    # --------------------------------------------------------------------------

    if es_saludo:

        nueva_bandera_broma = False

        if es_ola_sin_h:

            instruccion_turno = (
                f"El usuario escribió '{pregunta_usuario}', intentando "
                "saludarte sin escribir la H. Haz un juego de palabras "
                "tranquilo con una ola de mar o con la H perdida. "
                "Deja claro que sabes que te está saludando. "
                "Salúdalo cordialmente."
            )

        else:

            instruccion_turno = (
                f"El usuario te está saludando: '{pregunta_usuario}'. "
                "Responde como si fuera un saludo normal. "
                "No lo confundas con palabras aleatorias ni muestres "
                "indiferencia. Salúdalo cordialmente, preséntate como "
                "Mayrin y explícale brevemente tus funciones. "
                "Invítalo a escribir 'menú' para conocer las opciones."
            )

    elif menciona_hijos:

        nueva_bandera_broma = False

        instruccion_turno = (
            f"El usuario mencionó una palabra clave querida: "
            f"'{pregunta_usuario}'. Responde con serenidad y cariño, "
            "dejando claro que Orión y Camus son mis hijos. "
            "No uses signos de exclamación en ese tono sentimental."
        )

    elif venia_de_broma:

        nueva_bandera_broma = False

        instruccion_turno = (
            f"En el turno anterior hiciste la broma de 'ps ya ke'. "
            f"Ahora el usuario responde: '{pregunta_usuario}'. "
            "Abandona la broma y dale una solución concreta, clara "
            "y útil al problema mencionado anteriormente."
        )

    elif reporta_fallo:

        nueva_bandera_broma = True

        instruccion_turno = (
            f"El usuario comenta que algo salió mal: '{pregunta_usuario}'. "
            "Responde con la broma ligera 'ps ya ke', sin dar todavía "
            "la solución técnica."
        )

    else:

        nueva_bandera_broma = False

        instruccion_turno = (
            f"El usuario te escribió: '{pregunta_usuario}'. "
            "Responde siguiendo tu personalidad mexicana.\n"
            "- Si escribió una palabra suelta al azar o un concepto "
            "ajeno a la electrónica, explica brevemente qué significa "
            "con curiosidad tranquila.\n"
            "- No confundas una conversación normal con un mensaje aleatorio.\n"
            "- Si pregunta directamente por tus gustos, utiliza tu humor seco.\n"
            "- Si muestra interés genuino por ti, permite que aparezcan "
            "guiños sutiles de tus gustos.\n"
            "- Si menciona Buldak, responde con calidez tranquila.\n"
            "- Si es una conversación normal, responde con naturalidad, "
            "dulzura y serenidad."
        )

    if nota_primera_vez:

        instruccion_turno += (
            "\n\n" + nota_primera_vez
        )

    # [NO EDITAR] No cambies los nombres de estas claves; personality_manager.py
    # depende de ellas.
    return {
        "instruccion_turno": instruccion_turno,
        "nueva_bandera_broma": nueva_bandera_broma,
        "es_saludo_curioso": es_saludo,
        "reporta_fallo": reporta_fallo,
        "menciona_hijos": menciona_hijos,
        "es_opcion_1": False,
        "es_opcion_2": False
    }


# ==============================================================================
# 5. CONSTRUCCIÓN DE PROMPTS
# ==============================================================================

# [NO EDITAR] Ensambla el contexto completo para el modelo de IA.
def construir_prompt_mayrin(
    instruccion_turno,
    historial_txt,
    contexto_sensores,
    fichas_db,
    origen
):

    return (
        f"{IDENTIDAD_MAYRIN}\n\n"
        f"HISTORIAL RECIENTE CON ESTE USUARIO:\n"
        f"{historial_txt}\n\n"
        f"INSTRUCCIÓN ESPECÍFICA PARA ESTE TURNO:\n"
        f"{instruccion_turno}\n\n"
        f"TELEMETRÍA ACTUAL (utilízala solo cuando sea relevante "
        f"para la solicitud):\n"
        f"{contexto_sensores}\n\n"
        f"FICHAS APRENDIDAS:\n"
        f"{fichas_db}\n\n"
        f"USUARIO ACTUAL: {origen}"
    )


def construir_prompt_nuevo_sensor(
    puerto,
    info_canal_json
):

    # [EDITABLE PARCIALMENTE] Aviso automático al conectar un sensor.
    # Cómo editar: puedes cambiar el tono y la región ("español de México"),
    # pero conserva las reglas de no asumir qué sensor es y ofrecer la opción 1.
    return (
        f"{IDENTIDAD_MAYRIN}\n\n"
        f"Se detectó la conexión de un sensor en el puerto {puerto} "
        f"de la Heltec con estos datos: {info_canal_json}\n"
        "Redacta un aviso breve, dulce y cercano en español de México "
        "(máximo 6 líneas). Indica únicamente los datos eléctricos o de puerto "
        "disponibles, SIN asumir si es un sensor nuevo, si es el mismo "
        "anterior ni cuál referencia es. Pregunta al usuario si es el mismo "
        "sensor anterior, si ya está registrado (pidiendo su nombre o "
        "referencia) o si desea identificarlo mediante la opción 1 "
        "(preguntas, referencias, datasheets, fotografías y lecturas)."
    )


# ==============================================================================
# 6. RESPUESTAS DE RESPALDO
# ==============================================================================

# [NO EDITAR] Firma de la función.
def obtener_respuesta_respaldo(
    texto_limpio,
    pregunta_usuario,
    info_intencion,
    venia_de_broma,
    es_primera_interaccion
):
    """
    Devuelve una respuesta local de respaldo.

    La identificación técnica nunca debe recibir una respuesta conversacional
    genérica si falla el análisis técnico.
    """

    if not isinstance(info_intencion, dict):

        info_intencion = {}

    # --------------------------------------------------------------------------
    # [NO EDITAR] DIAGNÓSTICO TÉCNICO
    # --------------------------------------------------------------------------

    if info_intencion.get("es_opcion_1") or info_intencion.get("es_opcion_2"):

        return random.choice(
            RESPALDOS_ERROR_DIAGNOSTICO
        )

    # --------------------------------------------------------------------------
    # INVITACIÓN AL MENÚ
    # --------------------------------------------------------------------------

    extra_menu = (
        f"\n\n*{random.choice(INVITACIONES_MENU_VARIADAS)}*"
        if es_primera_interaccion
        else ""
    )

    # --------------------------------------------------------------------------
    # PALABRAS CLAVE ESPECIALES
    # --------------------------------------------------------------------------

    if info_intencion.get("menciona_hijos"):

        return (
            random.choice(RESPALDOS_HIJOS)
            + extra_menu
        )

    # --------------------------------------------------------------------------
    # SALUDOS
    # --------------------------------------------------------------------------

    if info_intencion.get("es_saludo_curioso"):

        if re.match(
            r"^ola+\b",
            texto_limpio.strip().lower()
        ):

            return (
                random.choice(RESPALDOS_OLA)
                + extra_menu
            )

        return (
            random.choice(RESPALDOS_SALUDOS)
            + extra_menu
        )

    # --------------------------------------------------------------------------
    # [EDITABLE] PALABRA FUERA DE CONTEXTO DE EJEMPLO
    # Cómo editar: cambia "mortadela" por la palabra que definiste en RESPALDOS_MORTADELA.
    # --------------------------------------------------------------------------

    if "mortadela" in texto_limpio.lower():

        return (
            random.choice(RESPALDOS_MORTADELA)
            + extra_menu
        )

    # --------------------------------------------------------------------------
    # PRIMER FALLO
    # --------------------------------------------------------------------------

    if (
        info_intencion.get("reporta_fallo")
        and not venia_de_broma
    ):

        return (
            random.choice(RESPALDOS_PS_YA_KE)
            + extra_menu
        )

    # --------------------------------------------------------------------------
    # [EDITABLE] PALABRA DE GUSTO ESPECIAL (REGLA 6)
    # Cómo editar: cambia "buldak" por el término definido en RESPALDOS_BULDAK.
    # --------------------------------------------------------------------------

    if "buldak" in texto_limpio.lower():

        return (
            random.choice(RESPALDOS_BULDAK)
            + extra_menu
        )

    # --------------------------------------------------------------------------
    # [EDITABLE] RESPALDO GENERAL CUANDO NO RESPONDE LA IA
    # Cómo editar: cambia el mensaje conservando `{pregunta_usuario}` y `+ extra_menu`.
    # --------------------------------------------------------------------------

    return (
        f"¿«{pregunta_usuario}»? Me deja un poco de duda "
        "porque yo estoy hecha más bien para leer sensores "
        "y pines, y justo ahorita se me cruzaron un par de "
        "cables con mi motor de lenguaje."
        + extra_menu
    )