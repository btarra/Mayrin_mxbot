import copy
import logging
import threading

import personalidad_mayrin as personalidad


class PersonalityManager:

    def __init__(self, config=None):

        self.logger = logging.getLogger(
            "Mayrin.PersonalityManager"
        )

        identidad_original = personalidad.IDENTIDAD_MAYRIN

        if (
            not isinstance(identidad_original, str)
            or not identidad_original.strip()
        ):

            raise ValueError(
                "La identidad original de Mayrin no es válida."
            )

        self.identidad_original = identidad_original
        self.identidad = identidad_original

        self.estados_usuarios = {}

        self.lock = threading.RLock()

        self.logger.info(
            "PersonalityManager iniciado correctamente."
        )

    # --------------------------------------------------
    # ESTADOS DE LOS USUARIOS
    # --------------------------------------------------

    def _obtener_estado(self, usuario_id):

        usuario_id = str(usuario_id).strip()

        if not usuario_id:

            raise ValueError(
                "El identificador del usuario no es válido."
            )

        if usuario_id not in self.estados_usuarios:

            self.estados_usuarios[usuario_id] = {
                "primera_interaccion": True,
                "venia_de_broma": False
            }

        return self.estados_usuarios[usuario_id]

    # --------------------------------------------------
    # OBTENER PERSONALIDAD
    # --------------------------------------------------

    def obtener_instrucciones(self):

        with self.lock:

            return self.identidad

    # --------------------------------------------------
    # ANALIZAR MENSAJE
    # --------------------------------------------------

    def analizar_mensaje(
        self,
        usuario_id,
        mensaje,
        es_opcion_1=False,
        es_opcion_2=False
    ):

        if (
            not isinstance(mensaje, str)
            or not mensaje.strip()
        ):

            raise ValueError(
                "El mensaje debe ser un texto válido."
            )

        usuario_id = str(usuario_id).strip()

        if not usuario_id:

            raise ValueError(
                "El identificador del usuario no es válido."
            )

        es_identificacion = bool(es_opcion_1 or es_opcion_2)

        with self.lock:

            estado = self._obtener_estado(
                usuario_id
            )

            primera_interaccion_anterior = (
                estado["primera_interaccion"]
            )

            venia_de_broma_anterior = (
                estado["venia_de_broma"]
            )

            # La identificación técnica no debe pasar
            # por el analizador conversacional.

            if es_identificacion:

                return {
                    "intencion": "identificacion_sensor",
                    "instruccion_turno": (
                        "Realiza un análisis técnico de sensores "
                        "basado exclusivamente en los datos y "
                        "evidencias proporcionados."
                    ),
                    "nueva_bandera_broma": (
                        venia_de_broma_anterior
                    ),
                    "_primera_interaccion_anterior": (
                        primera_interaccion_anterior
                    ),
                    "_venia_de_broma_anterior": (
                        venia_de_broma_anterior
                    )
                }

            texto_limpio = mensaje.lower().strip()

            resultado = (
                personalidad.analizar_intencion_conversacional(
                    texto_limpio=texto_limpio,
                    pregunta_usuario=mensaje,
                    es_opcion_2=False,
                    es_primera_interaccion=(
                        primera_interaccion_anterior
                    ),
                    venia_de_broma=(
                        venia_de_broma_anterior
                    )
                )
            )

            if not isinstance(resultado, dict):

                raise TypeError(
                    "El analizador de personalidad devolvió "
                    "un resultado inválido."
                )

            nueva_bandera_broma = resultado.get(
                "nueva_bandera_broma",
                venia_de_broma_anterior
            )

            if not isinstance(
                nueva_bandera_broma,
                bool
            ):

                nueva_bandera_broma = (
                    venia_de_broma_anterior
                )

                self.logger.warning(
                    "El analizador devolvió una bandera de "
                    "broma inválida."
                )

            estado["primera_interaccion"] = False

            estado["venia_de_broma"] = (
                nueva_bandera_broma
            )

            resultado["_primera_interaccion_anterior"] = (
                primera_interaccion_anterior
            )

            resultado["_venia_de_broma_anterior"] = (
                venia_de_broma_anterior
            )

            return resultado

    # --------------------------------------------------
    # CONSTRUIR PROMPT PRINCIPAL
    # --------------------------------------------------

    def construir_prompt(
        self,
        usuario_id,
        mensaje,
        historial_txt="",
        contexto_sensores="",
        fichas_db="",
        origen="desconocido",
        es_opcion_1=False,
        es_opcion_2=False
    ):

        info_intencion = self.analizar_mensaje(
            usuario_id=usuario_id,
            mensaje=mensaje,
            es_opcion_1=es_opcion_1,
            es_opcion_2=es_opcion_2
        )

        with self.lock:

            identidad_actual = self.identidad
            identidad_original = self.identidad_original

        prompt = personalidad.construir_prompt_mayrin(
            instruccion_turno=info_intencion.get(
                "instruccion_turno",
                ""
            ),
            historial_txt=historial_txt,
            contexto_sensores=contexto_sensores,
            fichas_db=fichas_db,
            origen=origen
        )

        if (
            not isinstance(prompt, str)
            or not prompt.strip()
        ):

            raise ValueError(
                "La función original devolvió un prompt inválido."
            )

        if identidad_actual != identidad_original:

            prompt = prompt.replace(
                identidad_original,
                identidad_actual,
                1
            )

        return {
            "prompt": prompt,
            "intencion": info_intencion
        }

    # --------------------------------------------------
    # CONSTRUIR PROMPT PARA UN NUEVO SENSOR
    # --------------------------------------------------

    def construir_prompt_nuevo_sensor(
        self,
        puerto,
        info_canal_json
    ):

        base = personalidad.construir_prompt_nuevo_sensor(
            puerto,
            info_canal_json
        )

        regla_neutral = (
            "\n\nREGLA OBLIGATORIA: Se detectó la conexión de un sensor en el canal, "
            "pero NO asumas si es un sensor nuevo, si es el mismo anterior ni cuál referencia es. "
            "Pregunta al usuario si es el mismo sensor anterior, si ya está registrado "
            "(solicitando su nombre o referencia) o si desea identificarlo mediante "
            "preguntas, referencias, datasheets, fotografías y lecturas."
        )

        if isinstance(base, str) and base.strip():
            return f"{base.strip()}{regla_neutral}"

        return regla_neutral.strip()

    # --------------------------------------------------
    # RESPUESTAS DE RESPALDO
    # --------------------------------------------------

    def obtener_respuesta_respaldo(
        self,
        mensaje,
        info_intencion,
        usuario_id=None,
        es_primera_interaccion=None
    ):

        if (
            not isinstance(mensaje, str)
            or not mensaje.strip()
        ):

            raise ValueError(
                "El mensaje para la respuesta de respaldo "
                "no es válido."
            )

        if not isinstance(info_intencion, dict):

            info_intencion = {}

        info_intencion = copy.deepcopy(
            info_intencion
        )

        venia_de_broma = info_intencion.get(
            "_venia_de_broma_anterior",
            False
        )

        if not isinstance(venia_de_broma, bool):

            venia_de_broma = False

        if es_primera_interaccion is None:

            es_primera_interaccion = (
                info_intencion.get(
                    "_primera_interaccion_anterior",
                    False
                )
            )

        if not isinstance(
            es_primera_interaccion,
            bool
        ):

            es_primera_interaccion = False

        texto_limpio = mensaje.lower().strip()

        return personalidad.obtener_respuesta_respaldo(
            texto_limpio=texto_limpio,
            pregunta_usuario=mensaje,
            info_intencion=info_intencion,
            venia_de_broma=venia_de_broma,
            es_primera_interaccion=es_primera_interaccion
        )

    # --------------------------------------------------
    # MODIFICAR PERSONALIDAD
    # --------------------------------------------------

    def modificar_personalidad(
        self,
        auth_manager,
        usuario_id,
        nuevas_instrucciones
    ):

        usuario_id = str(usuario_id).strip()

        if not usuario_id:

            raise ValueError(
                "El identificador del administrador no es válido."
            )

        if not isinstance(
            nuevas_instrucciones,
            str
        ):

            raise TypeError(
                "Las instrucciones deben ser texto."
            )

        nuevas_instrucciones = (
            nuevas_instrucciones.strip()
        )

        if not nuevas_instrucciones:

            raise ValueError(
                "La personalidad no puede estar vacía."
            )

        if not auth_manager.verificar_permiso(
            usuario_id,
            "modificar_personalidad"
        ):

            raise PermissionError(
                "No tienes permiso para modificar la personalidad."
            )

        with self.lock:

            self.identidad = nuevas_instrucciones

        self.logger.info(
            "La personalidad de Mayrin fue modificada por "
            "el administrador."
        )

        return True

    # --------------------------------------------------
    # RESTAURAR PERSONALIDAD ORIGINAL
    # --------------------------------------------------

    def restaurar_personalidad(
        self,
        auth_manager,
        usuario_id
    ):

        usuario_id = str(usuario_id).strip()

        if not usuario_id:

            raise ValueError(
                "El identificador del administrador no es válido."
            )

        if not auth_manager.verificar_permiso(
            usuario_id,
            "modificar_personalidad"
        ):

            raise PermissionError(
                "No tienes permiso para restaurar la personalidad."
            )

        with self.lock:

            self.identidad = self.identidad_original

        self.logger.info(
            "La personalidad original de Mayrin fue restaurada."
        )

        return True