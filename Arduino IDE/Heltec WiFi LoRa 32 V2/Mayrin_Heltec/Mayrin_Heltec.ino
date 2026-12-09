#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <WebServer.h>
#include <ESPmDNS.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <PubSubClient.h>
#include <ArduinoJson.h>
#include <time.h>
#include <stdlib.h>
#include <esp_system.h>
#include <driver/rtc_io.h>

#include "config.h"
#include "hivemq_ca.h"

// =====================================================
// Firmware 0.7.2 - OLED + MQTT + TLS + GPIO32
// Identidad de canal separada de identidad fisica del sensor.
// Comunicacion exclusiva por MQTT (sin dependencia de IP local).
// Toda la configuracion de red, IDs y topicos MQTT vive en config.h.
// =====================================================

#define FIRMWARE_VERSION "0.7.2"

// =====================================================
// CONFIGURACION OLED
// =====================================================

#define OLED_WIDTH 128
#define OLED_HEIGHT 64

#define OLED_SDA 4
#define OLED_SCL 15
#define OLED_RST 16
#define OLED_ADDRESS 0x3C

Adafruit_SSD1306 display(
    OLED_WIDTH,
    OLED_HEIGHT,
    &Wire,
    -1
);

bool oledDisponible = false;

unsigned long ultimaActualizacionOLED = 0;
const unsigned long INTERVALO_OLED = 200;

// =====================================================
// CONFIGURACION ADC - GPIO32 EXCLUSIVAMENTE
// =====================================================

#define PIN_SENSOR_ADC 32

#define INTERVALO_EXPLORACION_ADC 1000
#define NUM_MUESTRAS_ADC 16

// Perfil de deteccion electrica para el canal ADC GPIO32 con pulldown 47 kOhm.
#define VOLTAJE_REFERENCIA_DESCONECTADO_MV 142
#define TOLERANCIA_REFERENCIA_DESCONECTADO_MV 1

// Variacion maxima permitida dentro de las 16 muestras para considerar
// la senal electricamente plana en desconexion (margen minimo de 2 LSB).
#define MAX_VARIACION_ADC_DESCONECTADO 2

// Cantidad de lecturas consecutivas para confirmar conexion o desconexion.
// - Conexion: 3 lecturas (~3 s) para evitar falsos positivos por ruido.
// - Desconexion: 2 lecturas consecutivas constantes en 142 +/- 1 mV (~2 s).
//   Ninguna de estas 2 lecturas se publica como telemetria por MQTT.
#define CICLOS_CONFIRMACION_CONEXION 3
#define CICLOS_CONFIRMACION_DESCONEXION 2

// Umbral para distinguir circuito abierto (pull-up ~45k vs pulldown 47k -> ~1650 mV)
// de un sensor conectado entregando 0 V (ej. FC-51 detectando obstaculo -> < 400 mV).
#define UMBRAL_PULLUP_DESCONECTADO_MV 1000

unsigned long ultimaExploracionADC = 0;

// Identificador de arranque y contador para generar lecturas unicas.
uint32_t identificadorArranque = 0;
uint32_t contadorLecturas = 0;

uint8_t ciclosConexionADC = 0;
uint8_t ciclosDesconexionADC = 0;

// Control de constancia de voltaje, prueba de impedancia y salida serial limpia.
int ultimoVoltajeReferencia_mV = -1;
int ultimoVoltajePullUp_mV = 0;
bool avisoDesconectadoMostrado = false;

// Estado fisico/electrico clasificado. Antes de reunir evidencia suficiente,
// la presencia se mantiene DESCONOCIDA y no se publica como false.
bool sensorADCConectado = false;
bool estadoADCClasificado = false;

// Indica que ya se realizo la primera adquisicion ADC.
bool estadoADCInicializado = false;

// Indica que falta publicar el primer estado retenido.
bool estadoADCPendienteSincronizar = true;

int ultimoPromedioADC = 0;
int ultimoVoltajeADC = 0;
int ultimaVariacionADC = 0;

// Activa brevemente el pull-up interno del ESP32 (~45 kOhm) para distinguir
// un canal desconectado (solo pulldown 47 kOhm) de un sensor en nivel LOW (0 V).
int medirVoltajeConPullUpInterno() {

    rtc_gpio_pullup_en((gpio_num_t)PIN_SENSOR_ADC);
    delay(3);

    uint32_t suma_mV = 0;

    for (uint8_t i = 0; i < 4; i++) {
        suma_mV += analogReadMilliVolts(PIN_SENSOR_ADC);
        delay(1);
    }

    rtc_gpio_pullup_dis((gpio_num_t)PIN_SENSOR_ADC);

    return suma_mV / 4;
}

// =====================================================
// CLIENTE Y ESTADO MQTT
// =====================================================

WiFiClientSecure clienteTLS;
PubSubClient mqttClient(clienteTLS);

bool mqttDisponible = false;

unsigned long ultimoIntentoMQTT = 0;

const unsigned long INTERVALO_RECONEXION_MQTT = 5000;

// =====================================================
// CONFIGURACION NTP
// =====================================================

bool horaSincronizada = false;

unsigned long ultimoIntentoNTP = 0;

const unsigned long INTERVALO_NTP = 60000;

// =====================================================
// MENSAJES OLED - COLA
// =====================================================

#define CAPACIDAD_COLA 6
#define MAX_LINEAS_OLED 220

#define CARACTERES_LINEA 21
#define LINEAS_PAGINA 5

String colaMensajes[CAPACIDAD_COLA];
String colaTipos[CAPACIDAD_COLA];

int indiceEntrada = 0;
int indiceSalida = 0;
int cantidadMensajes = 0;

String mensajeOLED = "";
String tipoMensajeOLED = "";

String lineasOLED[MAX_LINEAS_OLED];

int totalLineasOLED = 0;
int desplazamientoOLED = 0;

bool mensajeRecibido = false;
bool esperandoRespuestaOLED = false;

unsigned long ultimoAvanceOLED = 0;
unsigned long momentoMensajeOLED = 0;

const unsigned long INTERVALO_SCROLL = 1800;
const unsigned long ESPERA_FINAL_MENSAJE = 5000;
const unsigned long ESPERA_ENTRE_MENSAJES = 1200;

// =====================================================
// WIFI Y SERVIDOR LOCAL
// =====================================================

WebServer servidor(HTTP_PORT);

bool mdnsIniciado = false;
bool servidorIniciado = false;

unsigned long ultimaComprobacionWiFi = 0;

const unsigned long INTERVALO_RECONEXION = 10000;

// =====================================================
// FUNCIONES AUXILIARES
// =====================================================

String obtenerIP() {

    if (WiFi.status() == WL_CONNECTED) {
        return WiFi.localIP().toString();
    }

    return "Desconectado";
}

// Devuelve UTC ISO-8601 solo cuando el reloj ya tiene una fecha valida.
String obtenerTimestampUTC() {

    time_t ahora = time(nullptr);

    if (ahora < 1700000000) {
        return "";
    }

    struct tm tiempoUTC;

    if (gmtime_r(&ahora, &tiempoUTC) == nullptr) {
        return "";
    }

    char buffer[25];

    strftime(
        buffer,
        sizeof(buffer),
        "%Y-%m-%dT%H:%M:%SZ",
        &tiempoUTC
    );

    return String(buffer);
}

// =====================================================
// IDENTIFICAR MENSAJES SALIENTES
// =====================================================

bool esRespuestaOLED(String tipo) {

    return (
        tipo == "telegram_salida" ||
        tipo == "ia_respuesta"
    );
}

// =====================================================
// SINCRONIZAR HORA PARA TLS
// =====================================================

bool sincronizarHora() {

    if (WiFi.status() != WL_CONNECTED) {
        return false;
    }

    Serial.println();
    Serial.println("[NTP] Sincronizando hora del sistema...");

    configTime(
        0,
        0,
        "pool.ntp.org",
        "time.nist.gov"
    );

    time_t ahora = time(nullptr);

    unsigned long inicio = millis();

    while (
        ahora < 1700000000 &&
        millis() - inicio < 15000
    ) {

        delay(500);

        ahora = time(nullptr);

        Serial.println("[NTP] Esperando sincronizacion...");
    }

    if (ahora >= 1700000000) {

        horaSincronizada = true;

        Serial.println("[NTP] Hora sincronizada correctamente.");

        return true;
    }

    horaSincronizada = false;

    Serial.println("[NTP] No se pudo sincronizar la hora.");

    return false;
}

// =====================================================
// INICIALIZAR OLED
// =====================================================

void iniciarOLED() {

    Serial.println();
    Serial.println("================================");
    Serial.println("[OLED] INICIANDO PANTALLA");
    Serial.println("================================");

    pinMode(OLED_RST, OUTPUT);

    digitalWrite(OLED_RST, HIGH);
    delay(20);

    digitalWrite(OLED_RST, LOW);
    delay(20);

    digitalWrite(OLED_RST, HIGH);
    delay(100);

    Wire.begin(OLED_SDA, OLED_SCL);

    oledDisponible = display.begin(
        SSD1306_SWITCHCAPVCC,
        OLED_ADDRESS,
        false
    );

    if (!oledDisponible) {

        Serial.println("[OLED] No se pudo inicializar.");
        Serial.println("[OLED] Revisar direccion I2C y pantalla.");

        return;
    }

    display.clearDisplay();

    display.setTextColor(SSD1306_WHITE);

    display.setTextSize(2);
    display.setCursor(20, 10);
    display.println("MAYRIN");

    display.setTextSize(1);
    display.setCursor(25, 38);
    display.println("Iniciando sistema...");

    display.display();

    Serial.println("[OLED] Pantalla inicializada.");
    Serial.println("[OLED] Resolucion: 128x64");
    Serial.println("[OLED] Direccion: 0x3C");
    Serial.println("================================");
}

// =====================================================
// OLED: NORMALIZAR EMOJIS
// =====================================================

void convertirEmojiOLED(String &salida, uint32_t cp) {

    if (
        cp == 0x1F600 || cp == 0x1F603 ||
        cp == 0x1F604 || cp == 0x1F601 ||
        cp == 0x1F606 || cp == 0x1F923
    ) {
        salida += ":D";
    }
    else if (cp == 0x1F602 || cp == 0x1F62D) {
        salida += ":'D";
    }
    else if (cp == 0x1F609) {
        salida += ";)";
    }
    else if (cp == 0x1F60D || cp == 0x1F970) {
        salida += "<3";
    }
    else if (cp == 0x1F618 || cp == 0x1F619) {
        salida += ":*";
    }
    else if (
        cp == 0x1F61E || cp == 0x1F622 ||
        cp == 0x1F625 || cp == 0x1F641
    ) {
        salida += ":(";
    }
    else if (
        cp == 0x1F620 || cp == 0x1F621 ||
        cp == 0x1F92C
    ) {
        salida += ">:(";
    }
    else if (cp == 0x1F914) {
        salida += "?";
    }
    else if (
        cp == 0x1F60A || cp == 0x1F642 ||
        cp == 0x1F607 || cp == 0x263A
    ) {
        salida += ":)";
    }
    else if (
        cp == 0x1F62E || cp == 0x1F632 ||
        cp == 0x1F631
    ) {
        salida += ":O";
    }
    else if (
        cp == 0x2764 || cp == 0x1F495 ||
        cp == 0x1F496 || cp == 0x1F497 ||
        cp == 0x1F498 || cp == 0x1F499 ||
        cp == 0x1F49A || cp == 0x1F49B ||
        cp == 0x1F49C || cp == 0x1F5A4 ||
        cp == 0x1F90D || cp == 0x1F90E
    ) {
        salida += "<3";
    }
    else if (
        cp == 0x1F44D || cp == 0x1F44C ||
        cp == 0x1F44F || cp == 0x1F64C ||
        cp == 0x1F64F
    ) {
        salida += "[OK]";
    }
    else if (cp == 0x1F44E) {
        salida += "[NO]";
    }
    else if (cp == 0x1F4AA) {
        salida += "[FUERZA]";
    }
    else if (
        cp == 0x26A0 || cp == 0x2757 ||
        cp == 0x2755 || cp == 0x1F6A8
    ) {
        salida += "[!]";
    }
    else if (cp == 0x1F525) {
        salida += "[FUEGO]";
    }
    else if (cp == 0x1F321) {
        salida += "[TEMP]";
    }
    else if (cp == 0x1F4A1) {
        salida += "[IDEA]";
    }
    else if (cp == 0x1F4A4) {
        salida += "[Zz]";
    }
    else if (cp == 0x1F389 || cp == 0x1F38A) {
        salida += "[FIESTA]";
    }
    else if (cp == 0x1F4A7 || cp == 0x1F4A6) {
        salida += "[AGUA]";
    }
    else if (cp == 0x1F4F1 || cp == 0x1F4BB) {
        salida += "[DISP]";
    }
    else if (cp == 0x1F50C) {
        salida += "[ENERGIA]";
    }
    else if (cp == 0x2705 || cp == 0x2714) {
        salida += "[OK]";
    }
    else if (cp == 0x274C || cp == 0x2716) {
        salida += "[X]";
    }
    else if (cp == 0x1F4CC || cp == 0x1F4CD) {
        salida += "[PIN]";
    }
    else if (
        cp == 0x1F4C8 || cp == 0x1F4C9 ||
        cp == 0x1F4CA
    ) {
        salida += "[GRAF]";
    }
}

// =====================================================
// OLED: NORMALIZAR TEXTO UTF-8
// =====================================================

String normalizarTextoOLED(String texto) {

    String resultado = "";
    resultado.reserve(texto.length() + 16);

    for (int i = 0; i < texto.length();) {

        uint8_t c = (uint8_t)texto[i];

        if (c == '\r') {
            i++;
            continue;
        }

        if (c == '\n' || c == '\t') {
            resultado += (c == '\n') ? '\n' : ' ';
            i++;
            continue;
        }

        if (c < 0x80) {

            if (c >= 0x20) {
                resultado += (char)c;
            }

            i++;
            continue;
        }

        uint32_t cp = 0;
        int bytes = 0;

        if ((c & 0xE0) == 0xC0) {
            cp = c & 0x1F;
            bytes = 2;
        }
        else if ((c & 0xF0) == 0xE0) {
            cp = c & 0x0F;
            bytes = 3;
        }
        else if ((c & 0xF8) == 0xF0) {
            cp = c & 0x07;
            bytes = 4;
        }
        else {
            i++;
            continue;
        }

        if (i + bytes > texto.length()) {
            break;
        }

        bool secuenciaValida = true;

        for (int j = 1; j < bytes; j++) {

            uint8_t siguiente = (uint8_t)texto[i + j];

            if ((siguiente & 0xC0) != 0x80) {
                secuenciaValida = false;
                break;
            }

            cp = (cp << 6) | (siguiente & 0x3F);
        }

        if (!secuenciaValida) {
            i++;
            continue;
        }

        i += bytes;

        if (
            cp == 0x00E1 || cp == 0x00C1 ||
            cp == 0x00E0 || cp == 0x00C0 ||
            cp == 0x00E2 || cp == 0x00C2 ||
            cp == 0x00E4 || cp == 0x00C4
        ) {
            resultado += (
                cp == 0x00C1 || cp == 0x00C0 ||
                cp == 0x00C2 || cp == 0x00C4
            ) ? 'A' : 'a';
        }
        else if (
            cp == 0x00E9 || cp == 0x00C9 ||
            cp == 0x00E8 || cp == 0x00C8 ||
            cp == 0x00EA || cp == 0x00CA ||
            cp == 0x00EB || cp == 0x00CB
        ) {
            resultado += (
                cp == 0x00C9 || cp == 0x00C8 ||
                cp == 0x00CA || cp == 0x00CB
            ) ? 'E' : 'e';
        }
        else if (
            cp == 0x00ED || cp == 0x00CD ||
            cp == 0x00EC || cp == 0x00CC ||
            cp == 0x00EE || cp == 0x00CE ||
            cp == 0x00EF || cp == 0x00CF
        ) {
            resultado += (
                cp == 0x00CD || cp == 0x00CC ||
                cp == 0x00CE || cp == 0x00CF
            ) ? 'I' : 'i';
        }
        else if (
            cp == 0x00F3 || cp == 0x00D3 ||
            cp == 0x00F2 || cp == 0x00D2 ||
            cp == 0x00F4 || cp == 0x00D4 ||
            cp == 0x00F6 || cp == 0x00D6
        ) {
            resultado += (
                cp == 0x00D3 || cp == 0x00D2 ||
                cp == 0x00D4 || cp == 0x00D6
            ) ? 'O' : 'o';
        }
        else if (
            cp == 0x00FA || cp == 0x00DA ||
            cp == 0x00F9 || cp == 0x00D9 ||
            cp == 0x00FB || cp == 0x00DB ||
            cp == 0x00FC || cp == 0x00DC
        ) {
            resultado += (
                cp == 0x00DA || cp == 0x00D9 ||
                cp == 0x00DB || cp == 0x00DC
            ) ? 'U' : 'u';
        }
        else if (cp == 0x00F1 || cp == 0x00D1) {
            resultado += (cp == 0x00D1) ? 'N' : 'n';
        }
        else if (cp == 0x00A1) {
            resultado += '!';
        }
        else if (cp == 0x00BF) {
            resultado += '?';
        }
        else if (cp == 0x00B0) {
            resultado += " grados";
        }
        else if (
            cp == 0xFE0F || cp == 0xFE0E ||
            cp == 0x200D ||
            (cp >= 0x1F3FB && cp <= 0x1F3FF)
        ) {
            // Ignorar selectores y modificadores.
        }
        else {
            convertirEmojiOLED(resultado, cp);
        }
    }

    return resultado;
}

// =====================================================
// OLED: AGREGAR LINEA
// =====================================================

void agregarLineaOLED(String linea) {

    if (totalLineasOLED >= MAX_LINEAS_OLED) {
        return;
    }

    lineasOLED[totalLineasOLED] = linea;

    totalLineasOLED++;
}

// =====================================================
// OLED: DIVIDIR TEXTO EN LINEAS
// =====================================================

void prepararTextoOLED(String texto) {

    texto = normalizarTextoOLED(texto);

    totalLineasOLED = 0;

    String linea = "";
    String palabra = "";

    for (int i = 0; i <= texto.length(); i++) {

        char c = (i < texto.length()) ? texto[i] : ' ';

        if (c == '\n') {

            if (palabra.length() > 0) {

                if (linea.length() > 0) {
                    linea += " ";
                }

                linea += palabra;
                palabra = "";
            }

            agregarLineaOLED(linea);
            linea = "";

            continue;
        }

        if (c == ' ' || i == texto.length()) {

            if (palabra.length() > 0) {

                if (linea.length() == 0) {

                    while (palabra.length() > CARACTERES_LINEA) {

                        agregarLineaOLED(
                            palabra.substring(0, CARACTERES_LINEA)
                        );

                        palabra = palabra.substring(CARACTERES_LINEA);
                    }

                    linea = palabra;
                }

                else if (
                    linea.length() +
                    palabra.length() + 1 <= CARACTERES_LINEA
                ) {

                    linea += " ";
                    linea += palabra;
                }

                else {

                    agregarLineaOLED(linea);

                    while (palabra.length() > CARACTERES_LINEA) {

                        agregarLineaOLED(
                            palabra.substring(0, CARACTERES_LINEA)
                        );

                        palabra = palabra.substring(CARACTERES_LINEA);
                    }

                    linea = palabra;
                }

                palabra = "";
            }

            continue;
        }

        palabra += c;
    }

    if (linea.length() > 0) {
        agregarLineaOLED(linea);
    }

    if (totalLineasOLED == 0) {
        agregarLineaOLED("Mensaje vacio");
    }

    Serial.print("[OLED] Lineas preparadas: ");
    Serial.println(totalLineasOLED);
}

// =====================================================
// OLED: AGREGAR MENSAJE A LA COLA
// =====================================================

void agregarMensajeColaOLED(
    String tipo,
    String texto
) {

    if (cantidadMensajes >= CAPACIDAD_COLA) {

        Serial.println("[OLED] Cola llena.");
        Serial.println("[OLED] Mensaje descartado.");

        return;
    }

    colaTipos[indiceEntrada] = tipo;
    colaMensajes[indiceEntrada] = texto;

    indiceEntrada++;

    if (indiceEntrada >= CAPACIDAD_COLA) {
        indiceEntrada = 0;
    }

    cantidadMensajes++;

    Serial.print("[OLED] Mensajes pendientes: ");
    Serial.println(cantidadMensajes);

    if (
        esperandoRespuestaOLED &&
        esRespuestaOLED(tipo)
    ) {

        Serial.println("[OLED] Respuesta de Mayrin recibida.");

        esperandoRespuestaOLED = false;
        mensajeRecibido = false;

        mensajeOLED = "";
        tipoMensajeOLED = "";

        totalLineasOLED = 0;
        desplazamientoOLED = 0;

        ultimoAvanceOLED = millis();
    }
}

// =====================================================
// OLED: INICIAR SIGUIENTE MENSAJE
// =====================================================

void iniciarSiguienteMensajeOLED() {

    if (
        cantidadMensajes == 0 ||
        mensajeRecibido ||
        esperandoRespuestaOLED
    ) {
        return;
    }

    tipoMensajeOLED = colaTipos[indiceSalida];
    mensajeOLED = colaMensajes[indiceSalida];

    colaTipos[indiceSalida] = "";
    colaMensajes[indiceSalida] = "";

    indiceSalida++;

    if (indiceSalida >= CAPACIDAD_COLA) {
        indiceSalida = 0;
    }

    cantidadMensajes--;

    prepararTextoOLED(mensajeOLED);

    desplazamientoOLED = 0;
    mensajeRecibido = true;

    momentoMensajeOLED = millis();
    ultimoAvanceOLED = millis();

    Serial.println("[OLED] Nuevo mensaje iniciado.");

    Serial.print("[OLED] Tipo: ");
    Serial.println(tipoMensajeOLED);
}

// =====================================================
// OLED: MOSTRAR MENSAJE ACTUAL
// =====================================================

void mostrarMensajeOLED() {

    if (!oledDisponible || !mensajeRecibido) {
        return;
    }

    display.clearDisplay();
    display.setTextColor(SSD1306_WHITE);
    display.setTextSize(1);
    display.setCursor(0, 0);

    if (tipoMensajeOLED == "telegram_entrada") {
        display.println("TELEGRAM - TU");
    }
    else if (esRespuestaOLED(tipoMensajeOLED)) {
        display.println("MAYRIN - RESPUESTA");
    }
    else {
        display.println("MAYRIN - MENSAJE");
    }

    display.drawLine(0, 10, 127, 10, SSD1306_WHITE);

    for (int i = 0; i < LINEAS_PAGINA; i++) {

        int posicion = desplazamientoOLED + i;

        if (posicion >= totalLineasOLED) {
            break;
        }

        display.setCursor(0, 13 + i * 10);
        display.println(lineasOLED[posicion]);
    }

    display.display();
}

// =====================================================
// OLED: FINALIZAR MENSAJE ACTUAL
// =====================================================

void finalizarMensajeOLED() {

    Serial.println("[OLED] Mensaje terminado.");

    mensajeRecibido = false;

    mensajeOLED = "";
    tipoMensajeOLED = "";

    totalLineasOLED = 0;
    desplazamientoOLED = 0;

    esperandoRespuestaOLED = false;

    ultimoAvanceOLED = millis();

    iniciarSiguienteMensajeOLED();
}

// =====================================================
// ACTUALIZAR OLED
// =====================================================

void actualizarOLED() {

    if (!oledDisponible) {
        return;
    }

    unsigned long ahora = millis();

    if (
        ahora - ultimaActualizacionOLED <
        INTERVALO_OLED
    ) {
        return;
    }

    ultimaActualizacionOLED = ahora;

    if (!mensajeRecibido && !esperandoRespuestaOLED) {
        iniciarSiguienteMensajeOLED();
    }

    if (esperandoRespuestaOLED) {
        return;
    }

    if (mensajeRecibido) {

        int maximoDesplazamiento = max(
            0,
            totalLineasOLED - LINEAS_PAGINA
        );

        if (
            desplazamientoOLED < maximoDesplazamiento &&
            ahora - ultimoAvanceOLED >= INTERVALO_SCROLL
        ) {

            desplazamientoOLED++;
            ultimoAvanceOLED = ahora;
        }

        else if (
            desplazamientoOLED >= maximoDesplazamiento
        ) {

            if (tipoMensajeOLED == "telegram_entrada") {

                if (cantidadMensajes > 0) {

                    if (
                        ahora - ultimoAvanceOLED >=
                        ESPERA_ENTRE_MENSAJES
                    ) {
                        finalizarMensajeOLED();
                    }
                }

                else {

                    esperandoRespuestaOLED = true;

                    Serial.println(
                        "[OLED] Esperando respuesta de Mayrin..."
                    );
                }
            }

            else if (
                ahora - ultimoAvanceOLED >=
                ESPERA_FINAL_MENSAJE
            ) {
                finalizarMensajeOLED();
            }
        }

        if (mensajeRecibido) {
            mostrarMensajeOLED();
            return;
        }
    }

    // Pantalla de estado.

    display.clearDisplay();
    display.setTextColor(SSD1306_WHITE);
    display.setTextSize(1);
    display.setCursor(0, 0);

    display.println("MAYRIN - HELTEC V2");

    display.drawLine(0, 11, 127, 11, SSD1306_WHITE);

    display.setCursor(0, 16);

    display.println(
        WiFi.status() == WL_CONNECTED
        ? "Wi-Fi: CONECTADO"
        : "Wi-Fi: DESCONECTADO"
    );

    display.setCursor(0, 28);
    display.print("IP: ");

    display.println(
        WiFi.status() == WL_CONNECTED
        ? WiFi.localIP().toString()
        : "---"
    );

    display.setCursor(0, 40);
    display.print("MQTT: ");

    display.println(
        mqttDisponible ? "CONECTADO" : "DESCONECTADO"
    );

    display.setCursor(0, 54);
    display.print("FW ");
    display.print(FIRMWARE_VERSION);

    display.display();
}

// =====================================================
// MQTT: PROCESAR MENSAJES RECIBIDOS
// =====================================================

void recibirMensajeMQTT(
    char* topico,
    byte* payload,
    unsigned int longitud
) {

    Serial.println();
    Serial.println("================================");
    Serial.println("[MQTT] MENSAJE RECIBIDO");
    Serial.println("================================");

    Serial.print("[MQTT] Topico: ");
    Serial.println(topico);

    Serial.print("[MQTT] Bytes: ");
    Serial.println(longitud);

    if (longitud == 0 || longitud > 4000) {

        Serial.println(
            "[MQTT] Mensaje vacio o demasiado grande."
        );

        return;
    }

    DynamicJsonDocument documento(4096);

    DeserializationError error = deserializeJson(
        documento,
        payload,
        longitud
    );

    if (error) {

        Serial.print("[MQTT] Error JSON: ");
        Serial.println(error.c_str());

        return;
    }

    String tipo = documento["tipo"] | "mensaje";
    String texto = documento["texto"] | "";

    if (texto.length() == 0) {

        Serial.println(
            "[MQTT] El mensaje no contiene texto."
        );

        return;
    }

    agregarMensajeColaOLED(tipo, texto);

    Serial.print("[MQTT] Tipo: ");
    Serial.println(tipo);

    Serial.println(
        "[MQTT] Mensaje agregado a la cola OLED."
    );

    Serial.println("================================");
}

// =====================================================
// MQTT: CONFIGURAR CLIENTE
// =====================================================

void configurarMQTT() {

    Serial.println();
    Serial.println("================================");
    Serial.println("[MQTT] CONFIGURANDO CLIENTE");
    Serial.println("================================");

    clienteTLS.setCACert(HIVEMQ_ROOT_CA);
    clienteTLS.setTimeout(10);

    mqttClient.setServer(
        MQTT_HOST,
        MQTT_PORT
    );

    mqttClient.setCallback(recibirMensajeMQTT);
    mqttClient.setBufferSize(4096);
    mqttClient.setKeepAlive(30);
    mqttClient.setSocketTimeout(10);

    Serial.println("[MQTT] Cliente configurado.");
    Serial.println("[MQTT] TLS con validacion CA.");

    Serial.print("[MQTT] Broker: ");
    Serial.print(MQTT_HOST);
    Serial.print(":");
    Serial.println(MQTT_PORT);

    Serial.print("[MQTT] Client ID: ");
    Serial.println(MQTT_CLIENT_ID);

    Serial.print("[MQTT] Device ID: ");
    Serial.println(DEVICE_ID);

    Serial.print("[MQTT] Sufijo instancia: ");
    Serial.println(
        strlen(SUFIJO_INSTANCIA) > 0
        ? SUFIJO_INSTANCIA
        : "(vacio - agente unico)"
    );

    Serial.println("[MQTT] Topicos activos (config.h -> concordar con Python/.env):");
    Serial.print("  - telemetria         -> ");
    Serial.println(TOPICO_ENTRADAS_ANALOGICAS);
    Serial.print("  - estado_sensor      -> ");
    Serial.println(TOPICO_ESTADO_SENSOR);
    Serial.print("  - eventos_sensor     -> ");
    Serial.println(TOPICO_EVENTOS_SENSOR);
    Serial.print("  - estado_dispositivo -> ");
    Serial.println(TOPICO_ESTADO_DISPOSITIVO);
    Serial.print("  - oled_entrada       -> ");
    Serial.println(TOPICO_TELEGRAM);
    Serial.print("  - oled_respuesta     -> ");
    Serial.println(TOPICO_IA);

    Serial.println("================================");
}

// =====================================================
// ADC: PUBLICAR ESTADO DEL SENSOR
// =====================================================

bool publicarEstadoSensorADC(
    const char* evento,
    const char* motivo,
    bool publicarEvento
) {

    if (!mqttClient.connected()) {
        Serial.println(
            "[ADC][MQTT] No se puede publicar estado: MQTT desconectado."
        );
        return false;
    }

    StaticJsonDocument<1024> documento;

    documento["tipo"] = "estado_canal";
    documento["evento"] = evento ? evento : "estado_desconocido";

    // Identidad del canal, NO de un sensor fisico.
    documento["canal_id"] = "heltec_gpio32_adc";
    documento["device_id"] = DEVICE_ID;
    documento["dispositivo"] = "heltec_wifi_lora_32_v2";
    documento["gpio"] = PIN_SENSOR_ADC;
    documento["interfaz"] = "ADC";

    if (!estadoADCClasificado) {
        Serial.println(
            "[ADC][ESTADO] Estado sin clasificar; no se publica presencia."
        );
        return false;
    }

    documento["estado_canal"] =
        sensorADCConectado ? "senal_detectada" : "sin_senal";

    // La medicion clasifica la senal electrica del canal.
    // No confirma presencia ni identidad de un sensor fisico.
    documento["clasificacion_electrica"] =
        sensorADCConectado
        ? "fuera_de_referencia"
        : "en_referencia";

    documento["senal_fuera_referencia"] = sensorADCConectado;
    documento["referencia_desconexion_detectada"] =
        !sensorADCConectado;
    documento["metodo_deteccion"] = "banda_referencia_con_pullup";
    documento["referencia_desconectado_mV"] =
        VOLTAJE_REFERENCIA_DESCONECTADO_MV;
    documento["tolerancia_referencia_mV"] =
        TOLERANCIA_REFERENCIA_DESCONECTADO_MV;
    documento["umbral_pullup_desconectado_mV"] =
        UMBRAL_PULLUP_DESCONECTADO_MV;
    documento["voltaje_pullup_mV"] = ultimoVoltajePullUp_mV;
    documento["ciclos_confirmacion"] = CICLOS_CONFIRMACION_DESCONEXION;
    documento["ciclos_confirmacion_conexion"] = CICLOS_CONFIRMACION_CONEXION;
    documento["ciclos_confirmacion_desconexion"] = CICLOS_CONFIRMACION_DESCONEXION;
    documento["max_variacion_adc_desconectado"] = MAX_VARIACION_ADC_DESCONECTADO;
    documento["motivo"] = motivo ? motivo : "sin_motivo";
    documento["voltaje_mV"] = ultimoVoltajeADC;
    documento["adc"] = ultimoPromedioADC;
    documento["variacion_adc"] = ultimaVariacionADC;
    documento["tiempo_ms"] = millis();

    String timestampEstado = obtenerTimestampUTC();
    if (timestampEstado.length() > 0) {
        documento["timestamp"] = timestampEstado;
    }

    documento["firmware"] = FIRMWARE_VERSION;

    const size_t longitudEsperada = measureJson(documento);

    if (documento.overflowed()) {
        Serial.println(
            "[ADC][JSON][ERROR] El documento JSON excedio su capacidad."
        );
        Serial.print("[ADC][JSON] Uso de memoria: ");
        Serial.println(documento.memoryUsage());
        Serial.print("[ADC][JSON] Capacidad: ");
        Serial.println(documento.capacity());
        return false;
    }

    char payload[1024] = {0};

    if (longitudEsperada >= sizeof(payload)) {
        Serial.println(
            "[ADC][JSON][ERROR] El buffer no alcanza para el JSON del estado."
        );
        Serial.print("[ADC][JSON] Longitud requerida: ");
        Serial.println(longitudEsperada);
        Serial.print("[ADC][JSON] Capacidad del buffer: ");
        Serial.println(sizeof(payload));
        return false;
    }

    const size_t longitudSerializada = serializeJson(
        documento,
        payload,
        sizeof(payload)
    );

    if (longitudSerializada == 0 ||
        longitudSerializada != longitudEsperada) {
        Serial.println(
            "[ADC][JSON][ERROR] La serializacion del estado no se completo."
        );
        Serial.print("[ADC][JSON] Longitud medida: ");
        Serial.println(longitudEsperada);
        Serial.print("[ADC][JSON] Longitud serializada: ");
        Serial.println(longitudSerializada);
        Serial.print("[ADC][JSON] Capacidad del buffer: ");
        Serial.println(sizeof(payload));
        return false;
    }

    bool eventoOK = true;

    // El evento se publica en su topico no retenido.
    if (publicarEvento) {
        eventoOK = mqttClient.publish(
            TOPICO_EVENTOS_SENSOR,
            payload,
            false
        );

        Serial.print("[ADC][EVENTO] Publicacion MQTT: ");
        Serial.println(eventoOK ? "OK" : "ERROR");
    }

    // El estado vigente se publica por separado y queda retenido.
    const bool estadoOK = mqttClient.publish(
        TOPICO_ESTADO_SENSOR,
        payload,
        true
    );

    Serial.print("[ADC][ESTADO] Publicacion retenida MQTT: ");
    Serial.println(estadoOK ? "OK" : "ERROR");

    if (!eventoOK) {
        Serial.println(
            "[ADC][EVENTO][AVISO] El estado retenido se intento publicar "
            "independientemente del evento."
        );
    }

    return estadoOK;
}

// =====================================================
// MQTT: PUBLICAR ESTADO DEL DISPOSITIVO
// =====================================================

bool publicarEstadoDispositivo(const char* estado) {

    if (!mqttClient.connected()) {
        return false;
    }

    StaticJsonDocument<512> documento;

    documento["tipo"] = "estado_dispositivo";
    documento["estado"] = estado;
    documento["device_id"] = DEVICE_ID;

    documento["dispositivo"] =
        "heltec_wifi_lora_32_v2";

    documento["firmware"] = FIRMWARE_VERSION;
    documento["tiempo_ms"] = millis();

    const size_t longitudEsperada = measureJson(documento);

    if (documento.overflowed() || longitudEsperada >= 512) {
        Serial.println(
            "[MQTT][JSON][ERROR] No se pudo construir el estado del dispositivo."
        );
        Serial.print("[MQTT][JSON] Uso de memoria: ");
        Serial.println(documento.memoryUsage());
        Serial.print("[MQTT][JSON] Longitud requerida: ");
        Serial.println(longitudEsperada);
        return false;
    }

    char payload[512] = {0};

    size_t longitud = serializeJson(
        documento,
        payload,
        sizeof(payload)
    );

    if (longitud == 0 || longitud != longitudEsperada) {
        Serial.println(
            "[MQTT][JSON][ERROR] Serializacion incompleta del estado del dispositivo."
        );
        Serial.print("[MQTT][JSON] Medida/serializada: ");
        Serial.print(longitudEsperada);
        Serial.print("/");
        Serial.println(longitud);
        return false;
    }

    bool publicado = mqttClient.publish(
        TOPICO_ESTADO_DISPOSITIVO,
        payload,
        true
    );

    Serial.print("[MQTT] Estado del dispositivo: ");
    Serial.println(publicado ? estado : "ERROR");

    return publicado;
}

// =====================================================
// MQTT: CONECTAR AL BROKER
// =====================================================

void conectarMQTT() {

    if (WiFi.status() != WL_CONNECTED) {
        return;
    }

    if (mqttClient.connected()) {
        mqttDisponible = true;
        return;
    }

    if (!horaSincronizada) {

        unsigned long ahora = millis();

        if (
            ahora - ultimoIntentoNTP >=
            INTERVALO_NTP
        ) {

            ultimoIntentoNTP = ahora;
            sincronizarHora();
        }

        if (!horaSincronizada) {
            return;
        }
    }

    Serial.println();
    Serial.println("================================");
    Serial.println("[MQTT] CONECTANDO A HIVEMQ");
    Serial.println("================================");

    // Last Will and Testament:
    // si el broker detecta una desconexion inesperada,
    // publicara este estado retenido.

    StaticJsonDocument<512> documentoLWT;

    documentoLWT["tipo"] = "estado_dispositivo";
    documentoLWT["estado"] = "desconectado";
    documentoLWT["device_id"] = DEVICE_ID;
    documentoLWT["dispositivo"] = "heltec_wifi_lora_32_v2";
    documentoLWT["firmware"] = FIRMWARE_VERSION;

    char mensajeLWT[512] = {0};

    const size_t longitudEsperadaLWT = measureJson(documentoLWT);

    if (documentoLWT.overflowed() ||
        longitudEsperadaLWT >= sizeof(mensajeLWT)) {
        Serial.println(
            "[MQTT][JSON][ERROR] Documento o buffer insuficiente para el LWT."
        );
        Serial.print("[MQTT][JSON] Uso de memoria LWT: ");
        Serial.println(documentoLWT.memoryUsage());
        Serial.print("[MQTT][JSON] Longitud requerida LWT: ");
        Serial.println(longitudEsperadaLWT);
        return;
    }

    size_t longitudLWT = serializeJson(
        documentoLWT,
        mensajeLWT,
        sizeof(mensajeLWT)
    );

    if (longitudLWT == 0 || longitudLWT != longitudEsperadaLWT) {
        Serial.println(
            "[MQTT][JSON][ERROR] Serializacion incompleta del mensaje LWT."
        );
        Serial.print("[MQTT][JSON] Medida/serializada LWT: ");
        Serial.print(longitudEsperadaLWT);
        Serial.print("/");
        Serial.println(longitudLWT);
        return;
    }

    bool conectado = mqttClient.connect(
        MQTT_CLIENT_ID,
        TOPICO_ESTADO_DISPOSITIVO,
        1,
        true,
        mensajeLWT
    );

    if (conectado) {

        mqttDisponible = true;

        Serial.println("[MQTT] Conexion establecida.");

        bool telegramOK = mqttClient.subscribe(
            TOPICO_TELEGRAM,
            1
        );

        bool iaOK = mqttClient.subscribe(
            TOPICO_IA,
            1
        );

        Serial.print("[MQTT] Suscripcion Telegram: ");
        Serial.println(telegramOK ? "OK" : "ERROR");

        Serial.print("[MQTT] Suscripcion IA: ");
        Serial.println(iaOK ? "OK" : "ERROR");

        // Publicar estado de dispositivo conectado.
        publicarEstadoDispositivo("conectado");

        // Sincronizar unicamente si ya existe una clasificacion.
        if (estadoADCClasificado) {

            bool sincronizado = publicarEstadoSensorADC(
                "estado_sincronizado",
                "conexion_o_reconexion_mqtt",
                false
            );

            if (sincronizado) {
                estadoADCPendienteSincronizar = false;
            }
            else {
                estadoADCPendienteSincronizar = true;
            }
        }
    }

    else {

        mqttDisponible = false;

        Serial.print("[MQTT] Error de conexion. Estado: ");
        Serial.println(mqttClient.state());

        char errorTLS[256] = {0};

        int codigoTLS = clienteTLS.lastError(
            errorTLS,
            sizeof(errorTLS)
        );

        Serial.print("[TLS] Codigo: ");
        Serial.println(codigoTLS);

        Serial.print("[TLS] Descripcion: ");
        Serial.println(errorTLS);

        Serial.println("[MQTT] Se reintentara la conexion.");
    }

    Serial.println("================================");
}

// =====================================================
// ADC: LEER GPIO32, DETECTAR Y PUBLICAR
// =====================================================

void explorarEntradasAnalogicas() {

    unsigned long ahora = millis();

    if (
        ahora - ultimaExploracionADC <
        INTERVALO_EXPLORACION_ADC
    ) {
        return;
    }

    ultimaExploracionADC = ahora;

    uint32_t sumaADC = 0;
    uint32_t sumaVoltaje = 0;

    int minimoADC = 4095;
    int maximoADC = 0;

    // Tomar muestras exclusivamente de GPIO32.

    for (
        uint8_t muestra = 0;
        muestra < NUM_MUESTRAS_ADC;
        muestra++
    ) {

        int lecturaADC = analogRead(PIN_SENSOR_ADC);

        uint32_t lectura_mV =
            analogReadMilliVolts(PIN_SENSOR_ADC);

        sumaADC += lecturaADC;
        sumaVoltaje += lectura_mV;

        if (lecturaADC < minimoADC) {
            minimoADC = lecturaADC;
        }

        if (lecturaADC > maximoADC) {
            maximoADC = lecturaADC;
        }

        delay(1);
    }

    int promedioADC =
        sumaADC / NUM_MUESTRAS_ADC;

    int voltaje_mV =
        sumaVoltaje / NUM_MUESTRAS_ADC;

    float voltaje =
        voltaje_mV / 1000.0f;

    int variacionADC =
        maximoADC - minimoADC;

    ultimoPromedioADC = promedioADC;
    ultimoVoltajeADC = voltaje_mV;
    ultimaVariacionADC = variacionADC;

    // La primera adquisicion ya se realizo.
    estadoADCInicializado = true;

    // ---------------------------------------------
    // CLASIFICACION POR REFERENCIA CONSTANTE + IMPEDANCIA (PULL-UP)
    // ---------------------------------------------

    const int diferenciaReferencia_mV = abs(
        voltaje_mV - VOLTAJE_REFERENCIA_DESCONECTADO_MV
    );

    const bool dentroBandaDesconexion =
        diferenciaReferencia_mV <=
        TOLERANCIA_REFERENCIA_DESCONECTADO_MV;

    const bool senalPlana =
        variacionADC <= MAX_VARIACION_ADC_DESCONECTADO;

    const bool estableRespectoAnterior =
        (ultimoVoltajeReferencia_mV < 0) ||
        (abs(voltaje_mV - ultimoVoltajeReferencia_mV) <=
         TOLERANCIA_REFERENCIA_DESCONECTADO_MV);

    const bool enReferenciaConstante =
        dentroBandaDesconexion &&
        senalPlana &&
        estableRespectoAnterior;

    // Solo se prueba el pull-up interno cuando la lectura cae en 142 +/- 1 mV.
    // Si el voltaje sube >= 1000 mV, no hay sensor jalando a GND (canal abierto).
    // Si se queda < 1000 mV, hay un sensor activo en LOW (como el FC-51 con obstaculo).
    bool canalSinSensor = false;

    if (enReferenciaConstante) {
        ultimoVoltajeReferencia_mV = voltaje_mV;
        ultimoVoltajePullUp_mV = medirVoltajeConPullUpInterno();
        canalSinSensor = (ultimoVoltajePullUp_mV >= UMBRAL_PULLUP_DESCONECTADO_MV);
    }
    else {
        ultimoVoltajeReferencia_mV = -1;
        ultimoVoltajePullUp_mV = 0;
    }

    bool clasificacionInicialADC = false;

    if (!estadoADCClasificado) {

        if (canalSinSensor) {

            ciclosDesconexionADC++;
            ciclosConexionADC = 0;

            if (ciclosDesconexionADC >= CICLOS_CONFIRMACION_DESCONEXION) {
                estadoADCClasificado = true;
                sensorADCConectado = false;
                clasificacionInicialADC = true;
            }
        }
        else {

            ciclosConexionADC++;
            ciclosDesconexionADC = 0;

            if (ciclosConexionADC >= CICLOS_CONFIRMACION_CONEXION) {
                estadoADCClasificado = true;
                sensorADCConectado = true;
                clasificacionInicialADC = true;
            }
        }

        if (clasificacionInicialADC) {

            ciclosConexionADC = 0;
            ciclosDesconexionADC = 0;
            estadoADCPendienteSincronizar = true;

            if (mqttClient.connected()) {
                bool publicado = publicarEstadoSensorADC(
                    "estado_inicial",
                    sensorADCConectado
                        ? "clasificacion_inicial_sensor_presente"
                        : "clasificacion_inicial_canal_abierto",
                    false
                );

                estadoADCPendienteSincronizar = !publicado;
            }
        }
        else {
            return;
        }
    }

    else if (sensorADCConectado) {

        // Solo cuenta como desconexion si 142 +/- 1 mV corresponde a circuito abierto.
        // Ninguna de estas 2 lecturas se envia por MQTT como telemetria.
        if (canalSinSensor) {

            ciclosDesconexionADC++;

            if (ciclosDesconexionADC >= CICLOS_CONFIRMACION_DESCONEXION) {

                sensorADCConectado = false;
                ciclosConexionADC = 0;
                ciclosDesconexionADC = 0;
                avisoDesconectadoMostrado = false;

                bool publicado = publicarEstadoSensorADC(
                    "canal_en_referencia",
                    "desconexion_confirmada_por_pullup",
                    true
                );

                estadoADCPendienteSincronizar = !publicado;
            }
            else {
                // Primera lectura en circuito abierto: se retiene sin enviar a MQTT.
                return;
            }
        }
        else {
            ciclosDesconexionADC = 0;
        }
    }

    else {

        // Detecta reconexion incluso si el sensor entra directamente en 0 V (obstaculo enfrente).
        if (!canalSinSensor) {

            ciclosConexionADC++;

            if (ciclosConexionADC >= CICLOS_CONFIRMACION_CONEXION) {

                sensorADCConectado = true;
                ciclosConexionADC = 0;
                ciclosDesconexionADC = 0;
                avisoDesconectadoMostrado = false;
                ultimoVoltajeReferencia_mV = -1;

                Serial.println(
                    "[ADC] Sensor detectado en GPIO32."
                );

                bool publicado = publicarEstadoSensorADC(
                    "canal_fuera_de_referencia",
                    "presencia_confirmada",
                    true
                );

                estadoADCPendienteSincronizar = !publicado;
            }
        }
        else {
            ciclosConexionADC = 0;
        }
    }

    // ---------------------------------------------
    // ESTADO DESCONECTADO: UN SOLO MENSAJE Y SILENCIO
    // ---------------------------------------------

    if (!sensorADCConectado) {

        if (!avisoDesconectadoMostrado) {
            Serial.print("[ADC] Canal desconectado (");
            Serial.print(voltaje_mV);
            Serial.print(" mV | pull-up: ");
            Serial.print(ultimoVoltajePullUp_mV);
            Serial.print(" mV durante ");
            Serial.print(CICLOS_CONFIRMACION_DESCONEXION);
            Serial.println(" lecturas).");
            avisoDesconectadoMostrado = true;
        }

        if (
            estadoADCPendienteSincronizar &&
            mqttClient.connected()
        ) {
            bool publicado = publicarEstadoSensorADC(
                "estado_sincronizado",
                "sincronizacion_estado_desconectado",
                false
            );

            if (publicado) {
                estadoADCPendienteSincronizar = false;
            }
        }

        return;
    }

    // ---------------------------------------------
    // ESTADO ELECTRICAMENTE PRESENTE
    // ---------------------------------------------

    avisoDesconectadoMostrado = false;

    Serial.println();
    Serial.println("================================");
    Serial.println("[ADC] GPIO32 - ADQUISICION");
    Serial.println("================================");

    Serial.print("[ADC] Promedio: ");
    Serial.println(promedioADC);

    Serial.print("[ADC] Minimo: ");
    Serial.println(minimoADC);

    Serial.print("[ADC] Maximo: ");
    Serial.println(maximoADC);

    Serial.print("[ADC] Variacion: ");
    Serial.println(variacionADC);

    Serial.print("[ADC] Voltaje: ");
    Serial.print(voltaje, 3);
    Serial.println(" V");

    Serial.print("[ADC] Referencia de desconexion: ");
    Serial.print(VOLTAJE_REFERENCIA_DESCONECTADO_MV);
    Serial.print(" +/- ");
    Serial.print(TOLERANCIA_REFERENCIA_DESCONECTADO_MV);
    Serial.println(" mV");

    if (enReferenciaConstante) {
        Serial.print("[ADC] Prueba pull-up: ");
        Serial.print(ultimoVoltajePullUp_mV);
        Serial.println(" mV (sensor activo en nivel bajo)");
    }

    Serial.println("[ADC] Estado: CONECTADO.");
    Serial.println("================================");

    // ---------------------------------------------
    // VERIFICAR MQTT
    // ---------------------------------------------

    if (!mqttClient.connected()) {

        Serial.println(
            "[ADC] MQTT desconectado. Lectura no publicada."
        );

        return;
    }

    // ---------------------------------------------
    // SINCRONIZAR ESTADO PENDIENTE
    // ---------------------------------------------

    if (estadoADCPendienteSincronizar) {

        bool publicado = publicarEstadoSensorADC(
            "estado_sincronizado",
            "recuperacion_de_comunicacion",
            false
        );

        if (publicado) {
            estadoADCPendienteSincronizar = false;
        }
    }

    // ---------------------------------------------
    // CONSTRUIR TELEMETRIA DEL CANAL ADC
    // ---------------------------------------------

    StaticJsonDocument<768> documento;

    // ID unico por adquisicion: nonce de arranque + contador monotono.
    contadorLecturas++;

    char lecturaID[32];

    snprintf(
        lecturaID,
        sizeof(lecturaID),
        "%08lX-%lu",
        (unsigned long)identificadorArranque,
        (unsigned long)contadorLecturas
    );

    documento["lectura_id"] = lecturaID;

    String timestampLectura = obtenerTimestampUTC();
    if (timestampLectura.length() > 0) {
        documento["timestamp"] = timestampLectura;
    }

    // No se asigna sensor_id porque GPIO32 es un canal.
    documento["canal_id"] = "heltec_gpio32_adc";

    documento["device_id"] = DEVICE_ID;
    documento["firmware"] = FIRMWARE_VERSION;

    documento["tipo"] = "lectura_analogica";

    // Valor electrico sin conversion a magnitud fisica.
    documento["valor"] = voltaje;
    documento["unidad"] = "V";

    documento["adc"] = promedioADC;
    documento["voltaje"] = voltaje;
    documento["voltaje_mV"] = voltaje_mV;

    documento["gpio"] = PIN_SENSOR_ADC;
    documento["interfaz"] = "ADC";

    documento["dispositivo"] =
        "heltec_wifi_lora_32_v2";

    documento["tiempo_ms"] = ahora;
    documento["muestras"] = NUM_MUESTRAS_ADC;

    documento["adc_min"] = minimoADC;
    documento["adc_max"] = maximoADC;

    documento["variacion_adc"] = variacionADC;

    documento["actividad_detectada"] = true;
    documento["clasificacion_electrica"] = "fuera_de_referencia";
    documento["senal_fuera_referencia"] = true;

    // Estado electrico del canal; no equivale a identidad fisica.
    documento["estado_canal"] = "senal_detectada";

    char payload[768] = {0};

    const size_t longitudEsperada = measureJson(documento);

    if (documento.overflowed()) {
        Serial.println(
            "[ADC][JSON][ERROR] El documento de telemetria excedio su capacidad."
        );
        Serial.print("[ADC][JSON] Uso de memoria: ");
        Serial.println(documento.memoryUsage());
        Serial.print("[ADC][JSON] Capacidad: ");
        Serial.println(documento.capacity());
        return;
    }

    if (longitudEsperada >= sizeof(payload)) {
        Serial.println(
            "[ADC][JSON][ERROR] Buffer insuficiente para la telemetria."
        );
        Serial.print("[ADC][JSON] Longitud requerida: ");
        Serial.println(longitudEsperada);
        Serial.print("[ADC][JSON] Capacidad: ");
        Serial.println(sizeof(payload));
        return;
    }

    size_t longitud = serializeJson(
        documento,
        payload,
        sizeof(payload)
    );

    if (longitud == 0 || longitud != longitudEsperada) {
        Serial.println(
            "[ADC][JSON][ERROR] Serializacion incompleta de telemetria."
        );
        Serial.print("[ADC][JSON] Medida/serializada: ");
        Serial.print(longitudEsperada);
        Serial.print("/");
        Serial.println(longitud);
        return;
    }

    bool publicado = mqttClient.publish(
        TOPICO_ENTRADAS_ANALOGICAS,
        payload
    );

    if (publicado) {

        Serial.println("[ADC][TELEMETRIA] Publicacion MQTT OK.");

        Serial.print("[ADC] Canal: ");
        Serial.println("heltec_gpio32_adc");

        Serial.print("[ADC] Voltaje: ");
        Serial.print(voltaje, 3);
        Serial.println(" V");
    }

    else {

        Serial.println(
            "[ADC][TELEMETRIA][MQTT][ERROR] Error publicando la lectura."
        );
    }

    Serial.println("================================");
}

// =====================================================
// MQTT: ACTUALIZAR CONEXION
// =====================================================

void actualizarMQTT() {

    if (WiFi.status() != WL_CONNECTED) {

        mqttDisponible = false;
        return;
    }

    if (mqttClient.connected()) {

        mqttClient.loop();

        mqttDisponible = mqttClient.connected();

        return;
    }

    mqttDisponible = false;

    unsigned long ahora = millis();

    if (
        ahora - ultimoIntentoMQTT >=
        INTERVALO_RECONEXION_MQTT
    ) {

        ultimoIntentoMQTT = ahora;

        conectarMQTT();
    }
}

// =====================================================
// HTTP LOCAL: PING
// =====================================================

void rutaPing() {

    String json = "{";

    json += "\"estado\":\"activo\",";

    json += "\"dispositivo\":\"";
    json += DEVICE_ID;
    json += "\",";

    json += "\"firmware\":\"";
    json += FIRMWARE_VERSION;
    json += "\"";

    json += "}";

    servidor.send(200, "application/json", json);
}

// =====================================================
// HTTP LOCAL: ESTADO
// =====================================================

void rutaEstado() {

    String json = "{";

    json += "\"device_id\":\"";
    json += DEVICE_ID;
    json += "\",";

    json += "\"device_name\":\"";
    json += DEVICE_NAME;
    json += "\",";

    json += "\"firmware\":\"";
    json += FIRMWARE_VERSION;
    json += "\",";

    json += "\"placa\":\"Heltec WiFi LoRa 32 V2\",";

    json += "\"microcontrolador\":\"ESP32\",";

    json += "\"wifi\":{";

    json += "\"conectado\":";
    json += (
        WiFi.status() == WL_CONNECTED
        ? "true" : "false"
    );

    json += ",\"ip\":\"";
    json += obtenerIP();
    json += "\",";

    json += "\"rssi\":";

    json += String(
        WiFi.status() == WL_CONNECTED
        ? WiFi.RSSI() : 0
    );

    json += "},";

    json += "\"mqtt\":{";

    json += "\"conectado\":";
    json += (mqttDisponible ? "true" : "false");

    json += "},";

    json += "\"sensor_adc\":{";

    json += "\"inicializado\":";
    json += (estadoADCInicializado ? "true" : "false");

    json += ",\"clasificado\":";
    json += (estadoADCClasificado ? "true" : "false");

    json += ",\"senal_fuera_referencia\":";
    if (!estadoADCClasificado) {
        json += "null";
    }
    else {
        json += (sensorADCConectado ? "true" : "false");
    }

    json += ",\"metodo_deteccion\":\"banda_referencia_con_pullup\"";
    json += ",\"referencia_desconectado_mV\":";
    json += String(VOLTAJE_REFERENCIA_DESCONECTADO_MV);
    json += ",\"tolerancia_referencia_mV\":";
    json += String(TOLERANCIA_REFERENCIA_DESCONECTADO_MV);
    json += ",\"umbral_pullup_desconectado_mV\":";
    json += String(UMBRAL_PULLUP_DESCONECTADO_MV);
    json += ",\"voltaje_pullup_mV\":";
    json += String(ultimoVoltajePullUp_mV);
    json += ",\"ciclos_confirmacion_conexion\":";
    json += String(CICLOS_CONFIRMACION_CONEXION);
    json += ",\"ciclos_confirmacion_desconexion\":";
    json += String(CICLOS_CONFIRMACION_DESCONEXION);

    json += ",\"gpio\":" + String(PIN_SENSOR_ADC);

    json += ",\"voltaje_mV\":";
    json += String(ultimoVoltajeADC);

    json += ",\"adc\":";
    json += String(ultimoPromedioADC);

    json += "}";

    json += ",\"oled\":{";

    json += "\"disponible\":";
    json += (oledDisponible ? "true" : "false");

    json += "},";

    json += "\"uptime_ms\":";
    json += String(millis());

    json += "}";

    servidor.send(200, "application/json", json);
}

// =====================================================
// HTTP LOCAL: CAPACIDADES
// =====================================================

void rutaCapacidades() {

    String json = "{";

    json += "\"wifi\":true,";
    json += "\"http\":true,";
    json += "\"mdns\":true,";
    json += "\"mqtt\":true,";

    json += "\"oled\":";
    json += (oledDisponible ? "true" : "false");

    json += ",\"lora_disponible\":true,";

    json += "\"protocolos\":[";

    json += "\"I2C\",\"ADC\",\"GPIO_DIGITAL\",\"MQTT\"";

    json += "],";

    json += "\"exploradores_implementados\":[";
    json += "\"ADC1\"";
    json += "],";

    json += "\"entradas_adc\":[32],";

    json += "\"sensores_soportados\":[]";

    json += "}";

    servidor.send(200, "application/json", json);
}

// =====================================================
// HTTP LOCAL: SENSORES
// =====================================================

void rutaSensores() {

    String json = "{";

    json += "\"habilitado\":true,";

    json += "\"mensaje\":\"GPIO32 es una entrada analogica; no representa por si sola un sensor fisico identificado\",";

    // No se reportan sensores fisicos confirmados.
    json += "\"cantidad\":0,";

    json += "\"sensores\":[],";

    // GPIO32 existe como canal aunque no haya un sensor clasificado.
    json += "\"cantidad_canales\":1";

    json += ",\"canales\":[";

    {

        json += "{";

        json += "\"canal_id\":\"heltec_gpio32_adc\",";

        json += "\"device_id\":\"";
        json += DEVICE_ID;
        json += "\",";

        json += "\"gpio\":" + String(PIN_SENSOR_ADC) + ",";

        json += "\"clasificado\":";
        json += (estadoADCClasificado ? "true" : "false");

        json += ",\"senal_fuera_referencia\":";
        if (!estadoADCClasificado) {
            json += "null";
        }
        else {
            json += (sensorADCConectado ? "true" : "false");
        }

        json += ",\"actividad_detectada\":";
        json += (estadoADCClasificado && sensorADCConectado
            ? "true" : "false");

        json += ",\"adc\":";
        json += String(ultimoPromedioADC);

        json += ",\"voltaje_mV\":";
        json += String(ultimoVoltajeADC);

        json += ",\"variacion_adc\":";
        json += String(ultimaVariacionADC);

        json += ",\"estado_canal\":\"";
        if (!estadoADCClasificado) {
            json += "desconocido";
        }
        else {
            json += (sensorADCConectado ? "senal_detectada" : "sin_senal");
        }
        json += "\"";

        json += "}";
    }

    json += "]}";

    servidor.send(200, "application/json", json);
}

// =====================================================
// HTTP LOCAL: RUTA NO ENCONTRADA
// =====================================================

void rutaNoEncontrada() {

    String json = "{";

    json += "\"error\":\"ruta_no_encontrada\",";

    json += "\"mensaje\":\"Ruta no disponible\"";

    json += "}";

    servidor.send(404, "application/json", json);
}

// =====================================================
// INICIAR SERVIDOR HTTP LOCAL
// =====================================================

void iniciarServidor() {

    if (servidorIniciado) {
        return;
    }

    servidor.on("/api/v1/ping", HTTP_GET, rutaPing);

    servidor.on("/api/v1/estado", HTTP_GET, rutaEstado);

    servidor.on("/api/v1/capacidades", HTTP_GET, rutaCapacidades);

    servidor.on("/api/v1/sensores", HTTP_GET, rutaSensores);

    servidor.onNotFound(rutaNoEncontrada);

    servidor.begin();

    servidorIniciado = true;

    Serial.println();
    Serial.println("Servidor HTTP iniciado.");

    Serial.print("Direccion IP: ");
    Serial.println(WiFi.localIP());

    Serial.print("Puerto: ");
    Serial.println(HTTP_PORT);
}

// =====================================================
// INICIAR SERVICIOS DE RED
// =====================================================

void iniciarServiciosRed() {

    if (WiFi.status() != WL_CONNECTED) {
        return;
    }

    if (!mdnsIniciado) {

        if (MDNS.begin(MDNS_HOST)) {

            mdnsIniciado = true;

            Serial.print("mDNS iniciado: ");
            Serial.print(MDNS_HOST);
            Serial.println(".local");
        }
    }

    iniciarServidor();
}

// =====================================================
// CONECTAR WIFI
// =====================================================

void conectarWiFi() {

    Serial.println();

    Serial.print("Conectando a Wi-Fi: ");
    Serial.println(WIFI_SSID);

    WiFi.mode(WIFI_STA);

    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);

    unsigned long inicio = millis();

    while (
        WiFi.status() != WL_CONNECTED &&
        millis() - inicio < 20000
    ) {

        Serial.println("Esperando conexion Wi-Fi...");

        actualizarOLED();

        delay(500);
    }

    if (WiFi.status() == WL_CONNECTED) {

        Serial.println();
        Serial.println("Wi-Fi conectado.");

        Serial.print("IP: ");
        Serial.println(WiFi.localIP());

        iniciarServiciosRed();
    }

    else {

        Serial.println("No se pudo conectar al Wi-Fi.");

        Serial.println(
            "Se seguira intentando en segundo plano."
        );
    }
}

// =====================================================
// COMPROBAR WIFI Y RECONEXION
// =====================================================

void comprobarWiFi() {

    if (WiFi.status() == WL_CONNECTED) {

        iniciarServiciosRed();
        return;
    }

    mqttDisponible = false;
    horaSincronizada = false;

    // La perdida de Wi-Fi/MQTT no demuestra una desconexion fisica.
    // Se conserva la ultima clasificacion local y se sincroniza al volver.
    if (estadoADCClasificado) {
        estadoADCPendienteSincronizar = true;
    }

    Serial.println(
        "[RED] Comunicacion perdida; se conserva el estado fisico local del canal."
    );

    unsigned long ahora = millis();

    if (
        ahora - ultimaComprobacionWiFi >=
        INTERVALO_RECONEXION
    ) {

        ultimaComprobacionWiFi = ahora;

        Serial.println(
            "Wi-Fi desconectado. Reintentando..."
        );

        mqttClient.disconnect();

        WiFi.disconnect();

        WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    }
}

// =====================================================
// CONFIGURAR GPIO32
// =====================================================

void configurarEntradasADC() {

    Serial.println();
    Serial.println("================================");
    Serial.println("[ADC] CONFIGURANDO GPIO32");
    Serial.println("================================");

    analogReadResolution(12);

    pinMode(PIN_SENSOR_ADC, INPUT);
    rtc_gpio_pullup_dis((gpio_num_t)PIN_SENSOR_ADC);
    rtc_gpio_pulldown_dis((gpio_num_t)PIN_SENSOR_ADC);

    analogSetPinAttenuation(
        PIN_SENSOR_ADC,
        ADC_11db
    );

    Serial.println("[ADC] Entrada configurada: GPIO32");
    Serial.println("[ADC] Resolucion: 12 bits");
    Serial.println("[ADC] Interfaz: ADC1");
    Serial.println("[ADC] Frecuencia de lectura: 1 segundo");
    Serial.print("[ADC] Referencia desconectado: ");
    Serial.print(VOLTAJE_REFERENCIA_DESCONECTADO_MV);
    Serial.print(" +/- ");
    Serial.print(TOLERANCIA_REFERENCIA_DESCONECTADO_MV);
    Serial.print(" mV (");
    Serial.print(CICLOS_CONFIRMACION_DESCONEXION);
    Serial.print(" lecturas constantes | pull-up >= ");
    Serial.print(UMBRAL_PULLUP_DESCONECTADO_MV);
    Serial.println(" mV)");

    Serial.println("[ADC] Deteccion de conexion habilitada.");

    Serial.println("================================");
}

// =====================================================
// SETUP
// =====================================================

void setup() {

    Serial.begin(115200);

    // Nonce distinto por arranque para evitar colisiones de lectura_id.
    identificadorArranque = esp_random();

    if (identificadorArranque == 0) {
        identificadorArranque = micros();
    }

    delay(1000);

    Serial.println();

    Serial.println("================================");

    Serial.println("MAYRIN - HELTEC V2");

    Serial.print("Firmware: ");
    Serial.println(FIRMWARE_VERSION);

    Serial.println("================================");

    iniciarOLED();

    configurarEntradasADC();

    configurarMQTT();

    conectarWiFi();

    ultimaComprobacionWiFi = millis();

    if (WiFi.status() == WL_CONNECTED) {

        ultimoIntentoNTP = millis();

        sincronizarHora();

        ultimoIntentoMQTT = millis();

        conectarMQTT();
    }

    actualizarOLED();
}

// =====================================================
// LOOP
// =====================================================

void loop() {

    comprobarWiFi();

    if (
        servidorIniciado &&
        WiFi.status() == WL_CONNECTED
    ) {

        servidor.handleClient();
    }

    actualizarMQTT();

    explorarEntradasAnalogicas();

    actualizarOLED();

    delay(2);
}
