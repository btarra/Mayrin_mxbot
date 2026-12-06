# Mayrin

**Mayrin** es un agente de inteligencia artificial diseñado para **interpretar, validar y presentar sensores y sus respectivas mediciones expresadas en una magnitud física**. Integra adquisición de señales mediante microcontroladores ESP32, transporte de telemetría por MQTT, procesamiento modular en Python, razonamiento asistido por Google Gemini e interacción conversacional a través de Telegram.

> **Nota personal del autor:** Si adaptas, estudias o extiendes este proyecto, te pido en lo posible **mantener el nombre de Mayrin**, ya que tiene un significado muy especial para mí.

---

## Características principales

- **Monitoreo de sensores vía MQTT:** recepción y validación continua de telemetría, estados de canal, eventos de conexión/desconexión y estado del dispositivo sobre MQTT con soporte TLS.
- **Interfaz conversacional en Telegram:** menú interactivo y comunicación en lenguaje natural para registrar sensores, consultar lecturas, revisar diagnósticos y gestionar el sistema de forma remota.
- **Identificación y calibración asistida con Google Gemini:** análisis técnico de sensores a partir de evidencias eléctricas, visuales y descriptivas, junto con soporte para modelos matemáticos de conversión a magnitudes físicas.
- **Gestión y consulta de datasheets:** indexación y extracción de información técnica desde hojas de datos en formato PDF para fundamentar las interpretaciones del agente.
- **Visualización en pantalla OLED:** soporte integrado en la versión para Heltec para desplegar información de estado e interacción directamente en la placa.

---

## Hardware soportado

El repositorio incluye **dos versiones de firmware** en la carpeta `Arduino IDE/` para adaptarse al hardware disponible:

1. **Heltec WiFi LoRa 32 V2** (`Mayrin_Heltec`): versión con adquisición analógica, conectividad Wi-Fi/MQTT TLS y soporte para la pantalla OLED integrada.
2. **ESP32-WROOM-32 DEVKIT V1** (`Mayrin_VROOM`): versión adaptada para la placa estándar ESP32-WROOM-32 sin pantalla OLED integrada.

### Especificación eléctrica del canal estándar

- **Pin estándar de adquisición:** `GPIO32` (entrada analógica ADC).
- **Referencia de sensor desconectado:** el montaje utiliza una resistencia **pulldown** (conectada a tierra / `GND`) de **42 kΩ** para mantener un voltaje constante de **142 mV**, el cual funciona como referencia eléctrica para identificar cuando no hay un sensor conectado al canal.

---

## Estructura del repositorio

```text
.
├── Arduino IDE/
│   ├── Mayrin_Heltec
│   └── Mayrin_VROOM
├── Python/
│   ├── .env
│   ├── admin_api.py
│   ├── ai_manager.py
│   ├── auth.py
│   ├── config.py
│   ├── datasheet_manager.py
│   ├── identificador_sensores.py
│   ├── logging_config.py
│   ├── main.py
│   ├── memory_manager.py
│   ├── models.py
│   ├── mqtt_manager.py
│   ├── personalidad_mayrin.py
│   ├── personality_manager.py
│   ├── requirements.txt
│   ├── sensor_manager.py
│   ├── telegram_manager.py
│   └── verificar_entorno.py
├── .gitignore
├── LICENSE
└── README.md
```

---

## Requisitos previos

Antes de desplegar el sistema, asegúrate de contar con:

- **Python 3.10 o superior** (compatible con Windows y Raspberry Pi OS / Linux).
- **Arduino IDE** con soporte instalado para placas ESP32 (para compilar y cargar el firmware).
- **Cuenta de Telegram:** necesaria para crear el bot mediante `@BotFather` (obtener `TELEGRAM_TOKEN`) y consultar tu identificador numérico con `@userinfobot` (`ADMIN_ID`).
- **Cuenta para Google Gemini (Google AI Studio):** necesaria para generar la clave `GEMINI_API_KEY`. *Nota: puedes utilizar tu correo institucional para crear la cuenta y gestionar el acceso.*
- **Acceso a un bróker MQTT:** configurado por defecto para pruebas con TLS, o adaptable a un clúster privado.

---

## Instalación y puesta en marcha (Backend Python)

### 1. Descargar el repositorio

Puedes clonar el repositorio con Git o descargarlo como ZIP desde el botón **Code → Download ZIP** en GitHub y extraerlo en tu equipo.

### 2. Crear entorno virtual e instalar dependencias

**En Windows (PowerShell):**
```powershell
cd Python
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

**En Raspberry Pi / Linux (Bash):**
```bash
cd Python
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### 3. Configurar las variables de entorno (`.env`)

Abre el archivo `Python/.env` y reemplaza todos los marcadores `PONER_AQUI_...` con tus credenciales reales:

- `TELEGRAM_TOKEN`: token generado por `@BotFather`.
- `GEMINI_API_KEY`: clave obtenida en Google AI Studio.
- `ADMIN_ID`: tu ID numérico de Telegram (sin `@`).
- `MQTT_CLIENT_ID`: identificador único para evitar desconexiones en brókeres públicos.
- `MAYRIN_SECRET_KEY`: clave secreta aleatoria de mínimo 32 caracteres.
- `DEVICE_TOKEN`: token de mínimo 32 caracteres para autenticar la placa física (obligatorio si `DEVICES_ENABLED=true`).

> Puedes generar claves seguras de más de 32 caracteres ejecutando:
> ```bash
> python -c "import secrets; print(secrets.token_hex(24))"
> ```

#### Aislamiento de múltiples instancias (`MQTT_SUFIJO_INSTANCIA`)

Todos los tópicos MQTT del backend (telemetría, estado de sensor, eventos, estado de dispositivo y tópicos de pantalla OLED) se configuran exclusivamente desde `Python/.env`, sin necesidad de editar archivos `.py`:

- **Un solo agente (configuración por defecto):** deja `MQTT_SUFIJO_INSTANCIA=` vacío. Mayrin utilizará los 6 tópicos base sin sufijo (`mayrin/sensores/heltec/analogicas`, `mayrin/sensores/heltec/estado`, `mayrin/sensores/heltec/eventos`, `mayrin/dispositivos/heltec/estado`, `mayrin/heltec/telegram/entrada` y `mayrin/heltec/ia/respuesta`).
- **Varios agentes simultáneos en el mismo bróker:** asigna un número o etiqueta en `MQTT_SUFIJO_INSTANCIA` (por ejemplo `MQTT_SUFIJO_INSTANCIA=/1`, `2` o `nuevo`). Al arrancar, `config.py`, `mqtt_manager.py` y `telegram_manager.py` normalizan automáticamente el valor (anteponiendo `/` si falta y bloqueando comodines `+` o `#`) y lo añaden al final de los 6 tópicos activos (por ejemplo, `mayrin/sensores/heltec/analogicas/1`), suscribiéndose estrictamente a esa ruta para evitar cruces de mensajes entre estaciones.
- **Requisitos adicionales por estación:** cuando operes múltiples instancias en paralelo, asigna también un `MQTT_CLIENT_ID`, `DEVICE_ID` y `TELEGRAM_TOKEN` propios a cada instancia, configura exactamente el mismo sufijo en su firmware `.ino` y reinicia `main.py` cada vez que modifiques `.env`.

### 4. Validar la configuración y ejecutar Mayrin

Antes del primer arranque, ejecuta el verificador incluido para comprobar que las dependencias y las variables obligatorias de `.env` estén correctamente configuradas:

```bash
python verificar_entorno.py
```

Si la validación finaliza con `[OK]`, inicia el sistema:

```bash
python main.py
```

---

## Configuración del firmware (Arduino IDE)

### Librerías requeridas para ESP32

Antes de compilar y cargar el firmware en la ESP32, asegúrate de instalar el paquete de tarjetas **esp32** (*Espressif Systems*) desde el **Gestor de Tarjetas** y las siguientes librerías desde el **Gestor de Librerías** de Arduino IDE:

**Librerías externas (instalar manualmente):**
- `Adafruit_BusIO`
- `Adafruit_GFX_Library` (`Adafruit_GFX.h`)
- `Adafruit_SSD1306` (`Adafruit_SSD1306.h`)
- `ArduinoJson` (`ArduinoJson.h`)
- `DallasTemperature`
- `ELMDuino`
- `Heltec_ESP32_Dev-Boards`
- `heltec-eink-modules`
- `OneWire`
- `PubSubClient` (`PubSubClient.h`)

**Librerías incluidas con el core de ESP32 (no requieren instalación adicional):**
- `WiFi.h`
- `WiFiClient.h`
- `WiFiClientSecure.h`
- `HTTPClient.h`
- `WebServer.h`
- `ESPmDNS.h`
- `Wire.h`
- Cabeceras estándar del entorno ESP32/C (`time.h`, `stdlib.h`, `esp_system.h`)

> **Archivos locales del sketch:** mantén `config.h` y `hivemq_ca.h` en la misma carpeta del archivo `.ino` para que la compilación y la validación TLS funcionen correctamente.

### Pasos de configuración y carga

1. Abre en **Arduino IDE** el archivo correspondiente a tu placa dentro de `Arduino IDE/`:
   - `Mayrin_Heltec` para **Heltec WiFi LoRa 32 V2**.
   - `Mayrin_VROOM` para **ESP32-WROOM-32 DEVKIT V1**.
2. Actualiza los parámetros propios de tu entorno antes de compilar:
   - Credenciales de red Wi-Fi (SSID y contraseña).
   - Identificador del dispositivo (`DEVICE_ID`, debe coincidir con `Python/.env`) y token de autenticación (`DEVICE_TOKEN`) si aplica.
   - Sufijo de instancia en los tópicos MQTT (`SUFIJO_INSTANCIA`): déjalo vacío (`""`) si ejecutas un solo agente, o coloca exactamente el mismo sufijo definido en `MQTT_SUFIJO_INSTANCIA` dentro de `Python/.env` (por ejemplo `"/1"`, `"/2"` o `"/nuevo"`), ya que el microcontrolador no lee el archivo `.env` del servidor.
   - Dirección IP o URL del servidor donde corre el backend Python y parámetros del bróker MQTT si utilizas uno privado.
   - Pin/canal ADC y referencia de desconexión solo en caso de modificar el montaje físico estándar (`GPIO32` con resistencia **pulldown** a tierra de **42 kΩ** para una referencia constante de **142 mV**).
3. Mantén intacta la estructura base de los tópicos MQTT y los campos de los mensajes JSON para garantizar la compatibilidad con el backend Python.
4. Selecciona la placa y el puerto COM/serial correspondiente y carga el programa.

---

## Para curiosos: ¿qué hace cada archivo?

Esta sección describe el propósito técnico de cada componente del repositorio para facilitar su estudio, auditoría o extensión.

### Carpeta `Python/`

| Archivo | Función dentro del sistema |
| :--- | :--- |
| **`.env`** | Archivo central de configuración con las variables de entorno del sistema (tokens, claves de API, parámetros MQTT, los 6 tópicos activos, `MQTT_SUFIJO_INSTANCIA`, seguridad e identificación de dispositivos). |
| **`main.py`** | Punto de entrada principal; orquesta la inicialización, conexión entre módulos, ejecución concurrente de servicios y cierre ordenado de Mayrin. |
| **`config.py`** | Carga, interpreta y valida las variables definidas en `.env`, aplicando automáticamente `MQTT_SUFIJO_INSTANCIA` a los 6 tópicos MQTT y verificando reglas de seguridad antes del arranque. |
| **`verificar_entorno.py`** | Script de diagnóstico previo que verifica la instalación de las librerías de `requirements.txt` y comprueba que los campos obligatorios de `.env` no conserven marcadores sin editar. |
| **`requirements.txt`** | Listado de dependencias externas de Python necesarias para ejecutar el proyecto. |
| **`logging_config.py`** | Configura el sistema centralizado de registros (*logs*) en consola y archivo para trazabilidad y depuración. |
| **`auth.py`** | Gestiona la autenticación y validación de credenciales tanto administrativas como de dispositivos físicos autorizados. |
| **`models.py`** | Define las estructuras y modelos de datos utilizados para validar solicitudes, entidades y respuestas internas del sistema. |
| **`admin_api.py`** | Expone los endpoints HTTP de administración y estado del servicio mediante FastAPI y Uvicorn. |
| **`mqtt_manager.py`** | Administra la conexión segura (TLS) con el bróker MQTT, se suscribe estrictamente a los tópicos configurados desde `.env`, valida paquetes entrantes y publica hacia el hardware. |
| **`sensor_manager.py`** | Núcleo de gestión de sensores: almacena lecturas, separa canales físicos de sensores confirmados, gestiona estados, eventos, historial y persistencia local en JSON. |
| **`identificador_sensores.py`** | Coordina la identificación técnica y el registro de fichas de sensores a partir de evidencia eléctrica, visual y documental. |
| **`datasheet_manager.py`** | Indexa, cachea y extrae texto relevante de hojas de datos técnicas (PDF) para suministrar contexto verificable al agente. |
| **`ai_manager.py`** | Interfaz con Google Gemini; construye contextos controlados, procesa consultas técnicas, interpreta evidencias y registra estadísticas de uso de la IA. |
| **`memory_manager.py`** | Administra el historial conversacional reciente por usuario para dar continuidad al diálogo sin desbordar el contexto. |
| **`personalidad_mayrin.py`** | Define el perfil base, directrices de comportamiento, estilo comunicativo e identidad del agente Mayrin. |
| **`personality_manager.py`** | Carga, ensambla y suministra las instrucciones de personalidad al gestor de IA durante la ejecución. |
| **`telegram_manager.py`** | Capa de interacción con el usuario en Telegram: gestiona comandos, menús interactivos, recepción de texto/imágenes, flujos de calibración, presentación de mediciones y envío hacia los tópicos OLED definidos en `.env`. |

### Carpeta `Arduino IDE/`

| Archivo | Función dentro del sistema |
| :--- | :--- |
| **`Mayrin_Heltec`** | Firmware para la placa **Heltec WiFi LoRa 32 V2**. Adquiere lecturas analógicas en `GPIO32`, evalúa estados de presencia/desconexión respecto a la referencia de 142 mV, gestiona la conexión Wi-Fi y MQTT sobre TLS, consulta el estado del núcleo y presenta información en la pantalla OLED integrada. |
| **`Mayrin_VROOM`** | Firmware adaptado para la placa **ESP32-WROOM-32 DEVKIT V1**. Implementa la adquisición de señales en `GPIO32`, detección de estado de canal frente a la referencia de 142 mV y comunicación Wi-Fi/MQTT TLS con el backend de Mayrin, prescindiendo del controlador de pantalla OLED. |

---

## Autor y licencia

- **Autor:** Bryan Manuel Tarra Hernández (`btarra833@uan.edu.co`)
- **Licencia:** Este proyecto se distribuye bajo la licencia **MIT**. Consulta el archivo [`LICENSE`](LICENSE) para más detalles.
