#ifndef MAYRIN_CONFIG_H
#define MAYRIN_CONFIG_H

#include <stdint.h>

// =========================================================================
// GUÍA RÁPIDA DE CONFIGURACIÓN — ¿QUÉ CAMBIAR SEGÚN TU ESCENARIO?
// =========================================================================
// Nota: Toda la comunicación con Mayrin Core viaja por MQTT en la nube,
// por lo que NO necesitas configurar IPs locales ni DEVICE_TOKEN aquí.
//
// 1. SIEMPRE OBLIGATORIO (1 solo agente o varios):
//    - WIFI_SSID / WIFI_PASSWORD : Tu red Wi-Fi (evitar redes institucionales
//                                  que bloquean el puerto MQTT 8883).
//
// 2. SOLO SI USAS VARIOS AGENTES SIMULTÁNEOS (mismo bróker o misma red):
//    - SUFIJO_INSTANCIA          : Asigna "/1", "/2", "/nuevo", etc. Debe
//                                  coincidir EXACTO con MQTT_SUFIJO_INSTANCIA
//                                  en Python/.env. Actualiza automáticamente
//                                  MQTT_CLIENT_ID y los 6 tópicos MQTT.
//    - MDNS_HOST                 : Usa un nombre distinto por placa si están
//                                  en la misma red Wi-Fi (ej. "mayrin-heltec-2").
//    - DEVICE_ID                 : Recomendado usar uno único por placa
//                                  (ej. "mayrin_heltec_02") y poner el mismo
//                                  en Python/.env.
//
// 3. REGLA CLAVE DE MQTT_CLIENT_ID:
//    - Debe ser ÚNICO por cada conexión activa al bróker.
//    - NUNCA pongas el mismo MQTT_CLIENT_ID en esta placa y en Python/.env,
//      ni el mismo en dos placas a la vez (el bróker las desconectará en bucle).
//    - Al editar SUFIJO_INSTANCIA, este ID cambia solo.
//
// 4. NORMALMENTE NO SE TOCA (valores por defecto / avanzado):
//    - DEVICE_NAME, HTTP_PORT (80).
//    - MQTT_HOST, MQTT_PORT y las rutas base de los 6 tópicos (editar solo si
//      usas bróker privado o tópicos propios, manteniendo coincidencia con .env).
// =========================================================================


// =========================================================================
// 1. CONFIGURACIÓN OBLIGATORIA (EDITAR SIEMPRE)
// =========================================================================

// --- Red Wi-Fi ---
// No usar redes institucionales, ya que suelen bloquear tráfico MQTT (puerto 8883).
// Se puede usar la conexión compartida del celular
const char* WIFI_SSID     = "TU_RED_WIFI";
const char* WIFI_PASSWORD = "TU_CONTRASENA_WIFI";


// =========================================================================
// 2. INSTANCIA E IDENTIDAD (EDITAR SOLO PARA MÚLTIPLES AGENTES)
// =========================================================================

// Sufijo de aislamiento para múltiples agentes en el mismo bróker MQTT:
// - Un solo agente  : dejar vacío "" (igual que MQTT_SUFIJO_INSTANCIA= en .env).
// - Varios agentes  : usar barra inicial, ej. "/1", "/2" o "/nuevo"
//                     (debe coincidir exactamente con MQTT_SUFIJO_INSTANCIA).
#define SUFIJO_INSTANCIA ""

// Identidad del hardware: DEVICE_ID debe coincidir exactamente con Python/.env.
const char* DEVICE_ID   = "mayrin_heltec_01";
const char* DEVICE_NAME = "Mayrin Heltec";

// Nombre mDNS en la red local (accesible como <MDNS_HOST>.local).
// Si conectas varias placas a la misma red Wi-Fi, usa un nombre único por placa.
const char* MDNS_HOST = "mayrin-heltec";


// =========================================================================
// 3. CONFIGURACIÓN AVANZADA (PUERTO LOCAL, BRÓKER Y TÓPICOS MQTT)
// =========================================================================
// Por defecto no requiere cambios. Si modificas algo aquí, asegúrate de que
// coincida con Python/.env (excepto MQTT_CLIENT_ID, que debe ser distinto).

// --- Servidor HTTP local de diagnóstico de la Heltec ---
const uint16_t HTTP_PORT = 80;

// --- Bróker MQTT ---
const char*    MQTT_HOST = "broker.hivemq.com";
const uint16_t MQTT_PORT = 8883;

// ID único de esta placa ante el bróker (DISTINTO al MQTT_CLIENT_ID de Python/.env).
const char* MQTT_CLIENT_ID = "mayrin_heltec_01_oled" SUFIJO_INSTANCIA;

// --- Tópicos de sensores y dispositivo (concordar con Python/.env) ---
// -> MQTT_TOPIC_TELEMETRIA
const char* TOPICO_ENTRADAS_ANALOGICAS =
    "mayrin/sensores/heltec/analogicas" SUFIJO_INSTANCIA;

// -> MQTT_TOPIC_ESTADO_SENSOR
const char* TOPICO_ESTADO_SENSOR =
    "mayrin/sensores/heltec/estado" SUFIJO_INSTANCIA;

// -> MQTT_TOPIC_EVENTOS_SENSOR
const char* TOPICO_EVENTOS_SENSOR =
    "mayrin/sensores/heltec/eventos" SUFIJO_INSTANCIA;

// -> MQTT_TOPIC_ESTADO_DISPOSITIVO
const char* TOPICO_ESTADO_DISPOSITIVO =
    "mayrin/dispositivos/heltec/estado" SUFIJO_INSTANCIA;

// --- Tópicos de pantalla OLED (concordar con Python/.env) ---
// -> MQTT_TOPIC_OLED_ENTRADA
const char* TOPICO_TELEGRAM =
    "mayrin/heltec/telegram/entrada" SUFIJO_INSTANCIA;

// -> MQTT_TOPIC_OLED_RESPUESTA
const char* TOPICO_IA =
    "mayrin/heltec/ia/respuesta" SUFIJO_INSTANCIA;

#endif
