import base64
import binascii
import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import threading
import time


class AuthManager:
    """
    Gestiona usuarios, permisos y tokens firmados de Mayrin.

    Los tokens son HMAC-SHA256 y se mantienen sin estado externo.
    La revocación se conserva en memoria durante la vida del proceso.
    """

    PERMISOS_ADMIN = {
        "consultar_ia",
        "consultar_sensores",
        "modificar_personalidad",
        "modificar_configuracion",
        "gestionar_usuarios",
    }

    PERMISOS_USUARIO = {
        "consultar_ia",
        "consultar_sensores",
    }

    DURACION_MAXIMA_TOKEN = 86400
    LONGITUD_MAXIMA_TOKEN = 4096
    LONGITUD_MAXIMA_ID = 128
    LONGITUD_MINIMA_SECRET = 32
    TOLERANCIA_RELOJ_SEGUNDOS = 60

    def __init__(self, config):
        self.logger = logging.getLogger("Mayrin.AuthManager")

        if not isinstance(config, dict):
            raise TypeError("La configuración de AuthManager debe ser un diccionario.")

        seguridad = config.get("seguridad", {})
        if not isinstance(seguridad, dict):
            raise TypeError("La sección 'seguridad' debe ser un diccionario.")

        admin_id = seguridad.get("admin_id")
        secret_key = seguridad.get("secret_key")

        if not isinstance(admin_id, (str, int)) or isinstance(admin_id, bool):
            raise ValueError("ADMIN_ID debe ser una cadena o un identificador entero.")

        self.admin_id = str(admin_id).strip()

        if not self.admin_id:
            raise ValueError("Falta configurar ADMIN_ID.")

        if len(self.admin_id) > self.LONGITUD_MAXIMA_ID:
            raise ValueError("ADMIN_ID supera la longitud permitida.")

        if not isinstance(secret_key, str):
            raise ValueError("MAYRIN_SECRET_KEY debe ser una cadena.")

        self.secret_key = secret_key.strip()

        if len(self.secret_key) < self.LONGITUD_MINIMA_SECRET:
            raise ValueError(
                "MAYRIN_SECRET_KEY debe tener al menos 32 caracteres."
            )

        self._secret_key_bytes = self.secret_key.encode("utf-8")

        self.usuarios = {}

        # Almacena JTI y fecha de expiración de los tokens revocados.
        self.tokens_revocados = {}

        self.lock = threading.RLock()
        self.logger.info("AuthManager iniciado.")

    # --------------------------------------------------
    # VALIDAR Y NORMALIZAR IDENTIFICADOR
    # --------------------------------------------------

    def _normalizar_usuario_id(self, usuario_id):
        if (
            usuario_id is None
            or isinstance(usuario_id, bool)
            or not isinstance(usuario_id, (str, int))
        ):
            raise ValueError("El identificador del usuario no es válido.")

        usuario_id = str(usuario_id).strip()

        if (
            not usuario_id
            or len(usuario_id) > self.LONGITUD_MAXIMA_ID
        ):
            raise ValueError("El identificador del usuario no es válido.")

        return usuario_id

    # --------------------------------------------------
    # LIMPIAR TOKENS REVOCADOS
    # --------------------------------------------------

    def _limpiar_tokens_revocados(self):
        ahora = int(time.time())

        expirados = [
            jti
            for jti, expiracion in self.tokens_revocados.items()
            if expiracion <= ahora
        ]

        for jti in expirados:
            self.tokens_revocados.pop(jti, None)

    # --------------------------------------------------
    # REGISTRAR USUARIO
    # --------------------------------------------------

    def registrar_usuario(
        self,
        usuario_id,
        nombre="Usuario",
        plataforma="desconocida",
    ):
        usuario_id = self._normalizar_usuario_id(usuario_id)
        es_admin = self.es_administrador(usuario_id)

        nombre = str(nombre)[:100]
        plataforma = str(plataforma)[:50]

        with self.lock:
            usuario_existente = self.usuarios.get(usuario_id)

            usuario = {
                "id": usuario_id,
                "nombre": nombre,
                "plataforma": plataforma,
                "es_administrador": es_admin,
                "activo": (
                    usuario_existente.get("activo", True)
                    if usuario_existente
                    else True
                ),
                "fecha_registro": (
                    usuario_existente.get("fecha_registro")
                    if usuario_existente
                    else time.time()
                ),
            }

            self.usuarios[usuario_id] = usuario
            return usuario.copy()

    # --------------------------------------------------
    # CONSULTAR USUARIO
    # --------------------------------------------------

    def obtener_usuario(self, usuario_id):
        try:
            usuario_id = self._normalizar_usuario_id(usuario_id)
        except ValueError:
            return None

        with self.lock:
            usuario = self.usuarios.get(usuario_id)
            return usuario.copy() if usuario is not None else None

    # --------------------------------------------------
    # IDENTIFICAR ADMINISTRADOR
    # --------------------------------------------------

    def es_administrador(self, usuario_id):
        try:
            usuario_id = self._normalizar_usuario_id(usuario_id)
        except ValueError:
            return False

        return hmac.compare_digest(usuario_id, self.admin_id)

    # --------------------------------------------------
    # COMPROBAR PERMISOS
    # --------------------------------------------------

    def tiene_permiso(self, usuario_id, permiso):
        try:
            usuario_id = self._normalizar_usuario_id(usuario_id)
        except ValueError:
            return False

        if not isinstance(permiso, str):
            return False

        with self.lock:
            usuario = self.usuarios.get(usuario_id)

            if usuario is not None and not usuario.get("activo", True):
                return False

            if self.es_administrador(usuario_id):
                return permiso in self.PERMISOS_ADMIN

            return permiso in self.PERMISOS_USUARIO

    def verificar_permiso(self, usuario_id, permiso):
        autorizado = self.tiene_permiso(usuario_id, permiso)

        if not autorizado:
            self.logger.warning(
                "Acceso denegado: usuario %s, permiso %s.",
                usuario_id,
                permiso,
            )

        return autorizado

    # --------------------------------------------------
    # DESACTIVAR USUARIO
    # --------------------------------------------------

    def desactivar_usuario(self, usuario_id, solicitante_id):
        if not self.verificar_permiso(
            solicitante_id,
            "gestionar_usuarios",
        ):
            raise PermissionError(
                "No tienes permiso para gestionar usuarios."
            )

        usuario_id = self._normalizar_usuario_id(usuario_id)

        if self.es_administrador(usuario_id):
            raise PermissionError(
                "No se puede desactivar al administrador."
            )

        with self.lock:
            usuario = self.usuarios.get(usuario_id)

            if usuario is None:
                return False

            usuario["activo"] = False
            return True

    # --------------------------------------------------
    # GENERAR TOKEN FIRMADO
    # --------------------------------------------------

    def generar_token(self, usuario_id, duracion=3600):
        usuario_id = self._normalizar_usuario_id(usuario_id)

        if isinstance(duracion, bool):
            raise ValueError("La duración del token no es válida.")

        if isinstance(duracion, float):
            if not math.isfinite(duracion) or not duracion.is_integer():
                raise ValueError("La duración del token debe ser un entero.")

        if not isinstance(duracion, (int, float, str)):
            raise ValueError("La duración del token no es válida.")

        if isinstance(duracion, str):
            duracion = duracion.strip()
            if not re.fullmatch(r"[0-9]+", duracion):
                raise ValueError("La duración del token debe ser un entero.")

        try:
            duracion = int(duracion)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("La duración del token no es válida.")

        if not 1 <= duracion <= self.DURACION_MAXIMA_TOKEN:
            raise ValueError(
                "La duración debe estar entre 1 segundo y 24 horas."
            )

        with self.lock:
            if not self.es_administrador(usuario_id):
                usuario = self.usuarios.get(usuario_id)

                if usuario is None or not usuario.get("activo", True):
                    raise PermissionError(
                        "El usuario no está registrado o está inactivo."
                    )

            ahora = int(time.time())
            datos = {
                "sub": usuario_id,
                "iat": ahora,
                "exp": ahora + duracion,
                "jti": secrets.token_urlsafe(16),
            }

            contenido = json.dumps(
                datos,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            ).encode("utf-8")

            payload = base64.urlsafe_b64encode(contenido).decode("ascii").rstrip("=")

            firma = hmac.new(
                self._secret_key_bytes,
                payload.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()

            self._limpiar_tokens_revocados()
            return f"{payload}.{firma}"

    # --------------------------------------------------
    # EXTRAER Y VALIDAR DATOS DE UN TOKEN
    # --------------------------------------------------

    def _decodificar_token(self, token):
        if not isinstance(token, str):
            return None

        if not 1 <= len(token) <= self.LONGITUD_MAXIMA_TOKEN:
            return None

        try:
            partes = token.split(".")
            if len(partes) != 2:
                return None

            payload, firma_recibida = partes

            if not re.fullmatch(r"[A-Za-z0-9_-]+", payload):
                return None

            if not re.fullmatch(r"[a-f0-9]{64}", firma_recibida):
                return None

            firma_correcta = hmac.new(
                self._secret_key_bytes,
                payload.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()

            if not hmac.compare_digest(firma_recibida, firma_correcta):
                return None

            relleno = "=" * (-len(payload) % 4)
            contenido = base64.b64decode(
                payload + relleno,
                altchars=b"-_",
                validate=True,
            )

            # Exigir codificación Base64 URL-safe canónica.
            payload_canonico = (
                base64.urlsafe_b64encode(contenido)
                .decode("ascii")
                .rstrip("=")
            )
            if not hmac.compare_digest(payload, payload_canonico):
                return None

            datos = json.loads(contenido.decode("utf-8"))

            if not isinstance(datos, dict):
                return None

            # No aceptar claims ausentes ni campos adicionales inesperados.
            if set(datos.keys()) != {"sub", "iat", "exp", "jti"}:
                return None

            usuario_id = datos.get("sub")
            identificador = datos.get("jti")
            emitido = datos.get("iat")
            expiracion = datos.get("exp")

            if (
                not isinstance(usuario_id, str)
                or not usuario_id
                or usuario_id != usuario_id.strip()
                or len(usuario_id) > self.LONGITUD_MAXIMA_ID
            ):
                return None

            if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", identificador or ""):
                return None

            # bool es una subclase de int en Python.
            if (
                isinstance(emitido, bool)
                or not isinstance(emitido, int)
                or isinstance(expiracion, bool)
                or not isinstance(expiracion, int)
            ):
                return None

            ahora = int(time.time())

            if emitido > ahora + self.TOLERANCIA_RELOJ_SEGUNDOS:
                return None

            if expiracion <= ahora or expiracion <= emitido:
                return None

            if (
                expiracion - emitido
                > self.DURACION_MAXIMA_TOKEN
            ):
                return None

            return datos

        except (
            ValueError,
            TypeError,
            KeyError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            binascii.Error,
            OverflowError,
        ):
            return None

    # --------------------------------------------------
    # VERIFICAR TOKEN
    # --------------------------------------------------

    def verificar_token(self, token):
        datos = self._decodificar_token(token)

        if datos is None:
            return False

        usuario_id = datos["sub"]

        with self.lock:
            self._limpiar_tokens_revocados()

            if datos["jti"] in self.tokens_revocados:
                return False

            if not self.es_administrador(usuario_id):
                usuario = self.usuarios.get(usuario_id)

                if usuario is None or not usuario.get("activo", True):
                    return False

            return True

    # --------------------------------------------------
    # REVOCAR TOKEN
    # --------------------------------------------------

    def revocar_token(self, token):
        datos = self._decodificar_token(token)

        if datos is None:
            return False

        with self.lock:
            self._limpiar_tokens_revocados()
            jti = datos["jti"]

            if jti in self.tokens_revocados:
                return False

            self.tokens_revocados[jti] = datos["exp"]

            self.logger.info(
                "Token revocado para el usuario %s.",
                datos["sub"],
            )
            return True

    # --------------------------------------------------
    # OBTENER USUARIO IDENTIFICADO POR TOKEN
    # --------------------------------------------------

    def obtener_usuario_token(self, token):
        datos = self._decodificar_token(token)

        if datos is None:
            return None

        usuario_id = datos["sub"]

        with self.lock:
            self._limpiar_tokens_revocados()

            if datos["jti"] in self.tokens_revocados:
                return None

            if not self.es_administrador(usuario_id):
                usuario = self.usuarios.get(usuario_id)

                if usuario is None or not usuario.get("activo", True):
                    return None

            return {
                "usuario_id": usuario_id,
                "expiracion": datos["exp"],
            }

    # --------------------------------------------------
    # CIERRE
    # --------------------------------------------------

    def cerrar(self):
        """
        AuthManager no mantiene conexiones ni hilos propios.
        El método existe para ofrecer una interfaz de ciclo de vida uniforme.
        """
        with self.lock:
            self.tokens_revocados.clear()
            self.usuarios.clear()
        self.logger.info("AuthManager cerrado.")
