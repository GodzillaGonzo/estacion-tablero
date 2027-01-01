# Estación meteorológica IoT con un ESP32 como servidor: del sensor al tablero online

Una estación meteorológica, que mide temperatura y humedad, publica sus mediciones utilizando el protocolo MQTT. Las recibe un **hub ESP32 que funciona como servidor completo**, con un consumo de alrededor de medio watt, las 24 horas:

- **broker MQTT propio**, sin depender de servicios externos;
- **servidor web** con un dashboard en tiempo real por WebSocket y vistas de 24 horas, 7 días y 30 días;
- **API HTTP** con el historial y el resumen por hora;
- **historial persistente** en su memoria flash, que sobrevive a los cortes de luz;
- **actualización por OTA**, sin cable.

Cada hora, el hub dispara una GitHub Action que procesa los datos con Python y pandas y los pasa a Google Sheets. Desde ahí, Data Studio (ex Looker Studio) arma un tablero público que se actualiza solo.

El disparo lo hace el propio ESP32 porque el programador de tareas de GitHub (cron) no es confiable: atrasa las corridas o directamente las saltea, sobre todo cerca de las horas en punto. Por eso el hub tiene su propio disparador. Al cerrar cada hora llama a la API de GitHub por HTTPS y lanza la Action en el momento justo. El cron queda solo como respaldo.

**Tablero en vivo:** [Estación meteorológica en Data Studio](https://datastudio.google.com/reporting/8ddd8d37-9aa7-48ea-8b9f-d9b14e760f5a)

**Dashboard en tiempo real, servido por el propio ESP32.** Así se ve dentro de la red local, en `http://hub.local`: el hub se anuncia por mDNS, así que no hace falta saber su IP.

<p align="center">
  <img src="img/dashboard-hub.png" alt="Dashboard del hub: temperatura, humedad y punto de rocío actuales (con la sensación: seco, agradable, húmedo, pesado u opresivo), gráficos de las últimas 24 horas y, al pie, el tiempo encendido y el último reinicio; arriba, los indicadores de la estación y de la sincronización con la nube" width="698">
</p>

- **Indicador de estado,** arriba a la derecha, con la hora del último dato y un código de colores: verde, estación en línea; amarillo, la estación no manda datos hace más de 2 minutos; rojo, el navegador perdió la conexión con el hub y está reintentando.
- **Indicador de sincronización con la nube,** al lado del anterior: verde, con la hora de la última carga completa; rojo, si pasaron más de 80 minutos sin una; gris, mientras espera la primera después de arrancar. No se pone verde cuando sale el pedido, sino cuando el script confirma que los datos ya están en la planilla.
- **Temperatura, humedad y punto de rocío actuales,** que se actualizan solos con cada medición, sin recargar la página.
- **Sensación según el punto de rocío:** seco (menos de 10 °C), agradable (de 10 a 16 °C), húmedo (de 16 a 20 °C), pesado (de 20 a 24 °C) u opresivo (24 °C o más). El punto de rocío mide cuánta agua tiene el aire, sin importar la temperatura: por eso un día de 26 °C puede sentirse pesado. Se calcula en el navegador, con la misma fórmula que usa el script.
- **Selector de período:** 24 horas, con el detalle cada 30 s, o 7 y 30 días, con el promedio por hora, una banda entre la mínima y la máxima de cada hora y los extremos del período con su fecha y hora.
- **Gráficos de temperatura y humedad,** con zoom arrastrando el mouse. Los cortes de luz o de red quedan como huecos: no se rellenan.
- **Pie:** cuánto hace que está encendido el hub y el motivo del último reinicio (corte de luz, OTA, watchdog…). Si el reinicio fue por una caída, el pie también dice en qué paso estaba el hub: lo anota en la memoria RTC, que sobrevive al reinicio, y así se diagnostica sin conectarle un cable.

Dentro de la red local lo abre cualquier computadora o celular, sin instalar nada: por ejemplo, en una planta o una fábrica de chacinados, una PC puede mostrar el tablero en tiempo real. Desde internet también es accesible, pero por seguridad el acceso está restringido y el link se comparte solo con quien corresponde. Para abrirlo al público, lo indicado es ponerlo detrás de un servidor profesional, con HTTPS y autenticación.

<p align="center">
  <img src="img/estacion-frente.jpg" alt="La estación de frente: display LCD con fecha, hora, humedad y temperatura; abajo, el ESP-01 y el sensor AM2302" height="245">
  <img src="img/hub-esp32.jpg" alt="El hub ESP32 visto desde arriba" height="245">
</p>
<p align="center">
  <img src="img/estacion-y-hub.jpg" alt="La estación y, adelante, el hub ESP32 alimentado por USB" width="619">
</p>

## Arquitectura

```mermaid
flowchart LR
    A["Estación ESP-01<br/>sensor T/H + display LCD"] -- MQTT --> B["Hub ESP32<br/>broker MQTT + historial en flash<br/>+ servidor web con WebSocket + API"]
    B -- WebSocket --> F["Navegador<br/>dashboard en tiempo real<br/>vistas de 24 h, 7 días y 30 días"]
    B -- "1 · trigger cada hora<br/>HTTPS a la API de GitHub<br/>(workflow_dispatch)" --> C["GitHub Action<br/>Python + pandas<br/>sync.py · cada hora<br/>auditar.py · cada 12 días"]
    C -- "2 · pide los datos<br/>HTTP GET /resumen y /historial" --> B
    C -- "3 · escribe<br/>API de Sheets" --> D["Google Sheets<br/>por_hora · por_dia · auditoria"]
    C -- "4 · confirma la carga<br/>HTTP POST /sincronizado" --> B
    D --> E["Data Studio<br/>tablero público"]
```

1. **Estación (ESP-01).** Lee temperatura y humedad cada 4 s, las muestra en su display LCD y las publica en el broker MQTT del hub, que guarda un punto cada 30 s.
2. **Hub (ESP32).** Es el corazón del sistema (detalle en la sección siguiente): broker MQTT, servidor web con dashboard en tiempo real, API HTTP e historial persistente en flash.
3. **Sincronización (este repo).** A los 2 minutos de cada hora, cuando la hora anterior ya está cerrada, el hub dispara la Action por la API de GitHub. El cron de GitHub queda solo de respaldo, en el minuto 10, porque atrasa o se saltea corridas; `concurrency` impide que dos sincronizaciones corran a la vez. La Action ejecuta `sync.py`, y la carga es **incremental**: lee la última hora que ya está en la planilla y le pide al hub solo las siguientes. Si el hub o internet se caen un rato, en la próxima corrida trae todo lo que falte, sin duplicar. Lo asentado no se toca: `por_dia` se recalcula solo desde el último día de la hoja, y un día queda asentado cuando entra una hora del siguiente. Al cerrarlo, revisa sus muestras en busca de valores atípicos (outliers; ver «Qué se calcula»). Al terminar, le avisa al hub, que muestra la hora en el dashboard; en ese mismo aviso le manda las horas corregidas.
4. **Auditoría.** Cada 12 días, al terminar la sincronización, la Action ejecuta `auditar.py`: rehace cada hora desde las muestras cada 30 s que guarda el hub, la compara con la planilla y anota el resultado en la hoja `auditoria`. Si alguien tocó una celda o borró una fila de `por_hora` sin querer, la corrige o la repone, y deja el valor de antes y el de después en la hoja `correcciones` (no se pierde la trazabilidad del dato). Lo que no puede comprobar con las muestras no lo toca: la corrida falla, GitHub avisa por mail y la auditoría se repite cada día hasta que dé bien. Son 12 días porque el hub guarda el detalle durante 14.
5. **Métricas (pandas).** Se calculan en Python, no en la herramienta de visualización, para que la lógica esté versionada y se pueda probar.
6. **Tablero (Data Studio).** Lee la planilla y no tiene lógica de negocio: solo agrega y dibuja.

## El hub ESP32

Un ESP32 con FreeRTOS, de doble núcleo, hace cinco trabajos a la vez:

- **Broker MQTT.** Recibe las mediciones de la estación. No hace falta un broker externo.
- **Servidor web con dashboard propio.** Lo sirve desde su memoria flash y se actualiza en vivo por WebSocket. Muestra la temperatura, la humedad y el punto de rocío actuales, y tiene gráficos de temperatura y humedad en tres vistas, 24 horas, 7 días y 30 días, y en las vistas largas muestra la máxima y la mínima del período con su fecha y hora.
- **API HTTP.** Entrega el historial, el resumen por hora y el estado del hub. De `/resumen` lee este repo.
- **Historial persistente.** Guarda el detalle de 14 días y el resumen horario en una partición propia de la flash, con archivos de solo agregar, para que un corte de luz no borre nada. El dashboard vive en otra partición aparte.
- **Disparo de la sincronización.** Cada hora le pide a GitHub que corra la Action. Lo hace por HTTPS, con el certificado raíz verificado y un token *fine-grained* que solo puede lanzar las Actions de este repo, y en una tarea aparte de FreeRTOS, para que el handshake TLS no frene al broker. El resultado queda en `/estado`.

Además, se actualiza por **OTA**: tanto el firmware como el dashboard se suben por Wi-Fi, sin cable.

### Endpoints

| Endpoint | Qué devuelve |
|---|---|
| `/` | el dashboard en tiempo real |
| `/ws` | WebSocket: cada medición nueva, el estado de la estación y el del hub, en JSON |
| `/historial` | CSV con las últimas 24 horas, un punto cada 30 s (`ts,t,h`) |
| `/historial?desde=<ts>` | CSV con todo el detalle guardado desde ese momento (hasta 14 días) |
| `/resumen?desde=<ts>` | CSV con una fila por hora desde ese momento: promedio, mínimo y máximo de temperatura y humedad |
| `/estado` | JSON con el estado de la estación, el tiempo encendido y el motivo del último reinicio, la memoria libre, el resultado del último disparo a GitHub y la hora de la última sincronización |
| `/caida` | diagnóstico de la última caída del hub: qué tarea, la causa y el recorrido de la pila |
| `/correcciones` | CSV con las horas que corrigió `sync.py`, con el formato de `/resumen` |
| `/sincronizado` | POST con clave: el aviso de `sync.py` de que la carga terminó bien, con la lista de horas corregidas |

- `ts` es la hora Unix en segundos, y los valores van en décimas (`273` = 27,3 °C).
- En `/historial` y `/resumen`, `&legible=1` agrega la fecha y hora local al final de cada línea y ordena de lo más nuevo a lo más viejo. Sirve para leerlo en el navegador; sin ese parámetro, la salida es la que usan el dashboard y el script.

## Qué se calcula

| Hoja | Una fila por | Contenido |
|---|---|---|
| `por_hora` | hora | promedio, mínimo y máximo de temperatura y humedad; punto de rocío; cantidad de muestras; marca de corrección |
| `por_dia` | día | máxima, mínima, amplitud térmica, promedios, horas de calor y de frío, cobertura de datos |
| `auditoria` | auditoría | fecha, resultado, horas comparadas con el hub, diferencias, corregidas |
| `correcciones` | dato corregido | fecha, origen, hoja, registro, dato, valor de antes y de después |

- **Punto de rocío:** fórmula de Magnus (a = 17,62; b = 243,12 °C), con la temperatura y la humedad promedio de la hora. El dashboard del hub usa la misma fórmula sobre la medición actual.
- **Horas de calor / frío:** horas cuyo promedio es ≥ 27 °C o < 19,5 °C. Son los mismos umbrales que usa el display de la estación.
- **Hora válida:** 30 muestras o más y ningún agujero de 20 minutos o más. Si no cumple, se asienta sin dato y con su cantidad de muestras.
- **Muestras atípicas (outliers):** un ruido eléctrico o alguien que apoya la mano en el sensor no es la temperatura del ambiente. Al cerrar el día, cada hora se compara con la anterior y la siguiente, muestra por muestra, con el criterio del boxplot: es atípica la que queda fuera de los bigotes (1,5 veces el rango intercuartil, con un mínimo de 3 °C o 10 puntos de humedad). Un cambio que se mantiene, como una ventana que queda abierta, no lo es.
- **Corrección:** la hora se recalcula sin las atípicas (`depurada`). Si lo que queda no alcanza para una hora válida, se estima solo el promedio, con el de las dos horas vecinas (`imputada`); la mínima y la máxima quedan vacías, porque un extremo se mide, no se estima. Si tampoco hay vecinas medidas, queda sin dato (`descartada`). Los cortes de luz o de red nunca se rellenan. El hub guarda las horas corregidas aparte (si es que las hay) y las dibuja en sus vistas de 7 y 30 días, para que coincidan con el tablero; sus mediciones originales no se modifican.
- **Cobertura:** horas con dato sobre horas posibles en el día. Las horas imputadas no cuentan. Sirve para ver si un día tuvo cortes de luz o de red.
- **Zona horaria:** UTC-3 fija (Argentina no tiene horario de verano). El hub trabaja en UTC y las fechas locales se arman en el script.

## Configuración

El script se configura por variables de entorno. En la Action vienen de los *secrets* del repo:

| Variable | Qué es |
|---|---|
| `HUB_URL` | dirección del hub accesible desde internet |
| `SHEET_ID` | ID de la planilla de Google |
| `GOOGLE_CREDENTIALS` | JSON de una cuenta de servicio de Google Cloud con acceso de editor a la planilla, o la ruta al archivo cuando se corre local |
| `HUB_CLAVE` | clave con la que el script le confirma al hub que la carga terminó bien |

Ninguna credencial ni dirección está en el código. La cuenta de servicio no tiene roles en el proyecto de Google Cloud: solo puede editar la planilla que se compartió con ella.

Para correrlo local:

```bash
python -m venv .venv
.venv/Scripts/pip install -r requirements.txt     # en Linux/Mac: .venv/bin/pip
# definir HUB_URL, SHEET_ID y GOOGLE_CREDENTIALS, y después:
.venv/Scripts/python sync.py
```

`verificar.py` hace la conciliación en dos pasos. Primero rehace cada hora desde las muestras del hub (o usa `/resumen`, si ya no las tiene) y la compara con `por_hora`; si coincide, recalcula los días desde `por_hora` y los compara con `por_dia` (si `por_hora` no coincide, el segundo paso no se corre, porque arrastraría el mismo error). Solo lee y sale con código 1 si encuentra alguna diferencia. Se corre igual que `sync.py`, con las mismas variables. `auditar.py` usa esa misma conciliación y, además, corrige.

## Stack

ESP-01 (ESP8266) · ESP32 / FreeRTOS · MQTT · WebSocket · LittleFS · OTA · Python 3.10 · pandas · gspread · GitHub Actions · Google Sheets API · Data Studio

## Próximos pasos

- Guardar también el detalle cada 30 s en PostgreSQL (Supabase), para no depender de la flash del hub.
- Una pantalla TFT táctil en el hub, como mini dashboard local con gráficos.

## Agradecimientos

A Martín Bello Lutter y a la EANT, donde aprendí electrónica, embebidos e IoT. Desarrollamos juntos varios proyectos de este tipo y, de hecho, nació esta estación meteorológica ahí. Y, sobre todo, pasamos muy lindos momentos trabajando y desarrollando sin parar.

## Licencia

[MIT](LICENSE): se puede usar, modificar y redistribuir libremente, manteniendo el aviso de autoría.
