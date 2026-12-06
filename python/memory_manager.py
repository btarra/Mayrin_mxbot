import json
import logging
import os
import tempfile
import threading

from datetime import datetime
from pathlib import Path


class MemoryManager:

    def __init__(self, config):

        self.logger = logging.getLogger(
            "Mayrin.MemoryManager"
        )

        configuracion = config.get("memoria")

        if not isinstance(configuracion, dict) or not configuracion.get("archivo"):
            raise ValueError(
                "Falta configurar la ruta del archivo de memoria."
            )

        ruta = Path(configuracion["archivo"])

        if not ruta.is_absolute():
            ruta = Path(__file__).resolve().parent / ruta

        self.archivo = ruta

        self.historial_maximo = int(
            configuracion.get("historial_maximo", 6)
        )

        if self.historial_maximo < 1:
            raise ValueError(
                "El historial máximo debe ser mayor que cero."
            )

        self.lock = threading.RLock()

        self.memoria = {}

        self.archivo.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        self._cargar_memoria()

        self.logger.info(
            "MemoryManager iniciado correctamente."
        )

    # --------------------------------------------------
    # NORMALIZAR IDENTIFICADOR DE USUARIO
    # --------------------------------------------------

    def _normalizar_usuario_id(self, usuario_id):

        if usuario_id is None:
            return ""

        return str(usuario_id).strip()

    # --------------------------------------------------
    # VALIDAR ESTRUCTURA DE MEMORIA
    # --------------------------------------------------

    def _validar_memoria(self, datos):

        if not isinstance(datos, dict):
            raise ValueError(
                "El formato de memoria no es válido."
            )

        memoria_validada = {}

        for usuario_id, historial in datos.items():

            uid = self._normalizar_usuario_id(usuario_id)

            if not uid or not isinstance(historial, list):
                continue

            mensajes_validos = []

            for mensaje in historial:

                if not isinstance(mensaje, dict):
                    continue

                rol = mensaje.get("rol")
                contenido = mensaje.get("contenido")
                fecha = mensaje.get("fecha")

                if rol not in ("user", "assistant"):
                    continue

                if not isinstance(contenido, str):
                    continue

                contenido_limpio = contenido.strip()

                if not contenido_limpio:
                    continue

                fecha_valida = (
                    fecha.strip()
                    if isinstance(fecha, str) and fecha.strip()
                    else None
                )

                mensajes_validos.append({
                    "rol": rol,
                    "contenido": contenido_limpio,
                    "fecha": fecha_valida
                })

            if mensajes_validos:
                memoria_validada[uid] = (
                    mensajes_validos[-self.historial_maximo:]
                )

        return memoria_validada

    # --------------------------------------------------
    # CARGAR MEMORIA
    # --------------------------------------------------

    def _cargar_memoria(self):

        with self.lock:

            if not self.archivo.exists():
                self.memoria = {}
                return

            try:

                with open(
                    self.archivo,
                    "r",
                    encoding="utf-8"
                ) as archivo:

                    datos = json.load(archivo)

                self.memoria = self._validar_memoria(datos)

                self.logger.info(
                    "Memoria cargada correctamente."
                )

            except (json.JSONDecodeError, OSError, ValueError):

                self.logger.exception(
                    "No se pudo cargar el archivo de memoria."
                )

                self.memoria = {}

                raise RuntimeError(
                    "No se pudo recuperar la memoria existente."
                )

    # --------------------------------------------------
    # GUARDAR MEMORIA
    # --------------------------------------------------

    def _guardar_memoria(self):

        archivo_temporal = None

        try:

            # Crear un archivo temporal único en el mismo
            # directorio para permitir el reemplazo atómico.

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.archivo.parent,
                prefix=f"{self.archivo.name}.",
                suffix=".tmp",
                delete=False
            ) as archivo:

                archivo_temporal = Path(archivo.name)

                json.dump(
                    self.memoria,
                    archivo,
                    ensure_ascii=False,
                    indent=4
                )

                archivo.flush()
                os.fsync(archivo.fileno())

            os.replace(
                archivo_temporal,
                self.archivo
            )

        except Exception:

            self.logger.exception(
                "No se pudo guardar la memoria."
            )

            if archivo_temporal is not None:

                try:

                    if archivo_temporal.exists():
                        archivo_temporal.unlink()

                except OSError:

                    self.logger.warning(
                        "No se pudo eliminar el archivo temporal."
                    )

            raise

    # --------------------------------------------------
    # AGREGAR MENSAJE
    # --------------------------------------------------

    def agregar_mensaje(
        self,
        usuario_id,
        contenido,
        rol="user"
    ):

        usuario_id = self._normalizar_usuario_id(usuario_id)

        if not usuario_id:
            raise ValueError(
                "El identificador del usuario no es válido."
            )

        if not isinstance(contenido, str):
            raise TypeError(
                "El contenido del mensaje debe ser texto."
            )

        contenido = contenido.strip()

        if not contenido:
            raise ValueError(
                "El mensaje no puede estar vacío."
            )

        if rol not in ("user", "assistant"):
            raise ValueError(
                "El rol debe ser user o assistant."
            )

        with self.lock:

            usuario_existia = (
                usuario_id in self.memoria
            )

            historial_anterior = (
                self.memoria.get(usuario_id, []).copy()
            )

            if not usuario_existia:
                self.memoria[usuario_id] = []

            mensaje = {
                "rol": rol,
                "contenido": contenido,
                "fecha": datetime.now().isoformat()
            }

            self.memoria[usuario_id].append(mensaje)

            self.memoria[usuario_id] = (
                self.memoria[usuario_id][
                    -self.historial_maximo:
                ]
            )

            try:

                self._guardar_memoria()

            except Exception:

                if usuario_existia:

                    self.memoria[usuario_id] = historial_anterior

                else:

                    self.memoria.pop(
                        usuario_id,
                        None
                    )

                raise

            return mensaje.copy()

    # --------------------------------------------------
    # OBTENER HISTORIAL
    # --------------------------------------------------

    def obtener_historial(self, usuario_id):

        usuario_id = self._normalizar_usuario_id(usuario_id)

        if not usuario_id:
            return []

        with self.lock:

            historial = self.memoria.get(
                usuario_id,
                []
            )

            return [
                mensaje.copy()
                for mensaje in historial
            ]

    # --------------------------------------------------
    # PREPARAR HISTORIAL PARA GEMINI
    # --------------------------------------------------

    def obtener_historial_gemini(self, usuario_id):

        historial = self.obtener_historial(
            usuario_id
        )

        historial_gemini = []

        for mensaje in historial:

            rol = mensaje["rol"]

            if rol == "assistant":
                rol = "model"

            historial_gemini.append({
                "role": rol,
                "parts": [
                    {
                        "text": mensaje["contenido"]
                    }
                ]
            })

        return historial_gemini

    # --------------------------------------------------
    # LIMPIAR HISTORIAL
    # --------------------------------------------------

    def limpiar_historial(self, usuario_id):

        usuario_id = self._normalizar_usuario_id(usuario_id)

        if not usuario_id:
            return False

        with self.lock:

            if usuario_id not in self.memoria:
                return False

            historial_anterior = (
                self.memoria[usuario_id].copy()
            )

            del self.memoria[usuario_id]

            try:

                self._guardar_memoria()

            except Exception:

                self.memoria[usuario_id] = historial_anterior
                raise

            self.logger.info(
                "Historial eliminado para el usuario %s.",
                usuario_id
            )

            return True

    # --------------------------------------------------
    # ELIMINAR UN MENSAJE
    # --------------------------------------------------

    def eliminar_mensaje(
        self,
        usuario_id,
        indice
    ):

        usuario_id = self._normalizar_usuario_id(usuario_id)

        if not usuario_id:
            return False

        if (
            isinstance(indice, bool)
            or not isinstance(indice, int)
        ):

            raise TypeError(
                "El índice debe ser un número entero."
            )

        with self.lock:

            historial = self.memoria.get(
                usuario_id
            )

            if not historial or indice < 0 or indice >= len(historial):
                return False

            historial_anterior = historial.copy()

            historial.pop(indice)

            if not historial:
                del self.memoria[usuario_id]

            try:

                self._guardar_memoria()

            except Exception:

                self.memoria[usuario_id] = historial_anterior
                raise

            return True

    # --------------------------------------------------
    # CONSULTAS DE ESTADO Y CIERRE
    # --------------------------------------------------

    def contar_mensajes(self, usuario_id):

        usuario_id = self._normalizar_usuario_id(usuario_id)

        if not usuario_id:
            return 0

        with self.lock:
            return len(self.memoria.get(usuario_id, []))

    def obtener_resumen(self):

        with self.lock:

            total_mensajes = sum(
                len(historial)
                for historial in self.memoria.values()
            )

            return {
                "usuarios_activos": len(self.memoria),
                "total_mensajes": total_mensajes,
                "historial_maximo": self.historial_maximo
            }

    def cerrar(self):

        with self.lock:
            self.logger.info(
                "MemoryManager cerrado correctamente."
            )