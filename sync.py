"""Sincroniza el resumen por hora de la estación con una planilla de Google.

Principio: lo asentado no se toca. Cada corrida trabaja solo con lo nuevo.

1. por_hora: lee la última hora asentada (columna ts), le pide al hub las horas
   siguientes (/resumen) y su detalle (/historial), las valida y las agrega.
   La hora que no es representativa se asienta vacía, con su cantidad de muestras.
2. por_dia: recalcula desde el día más reciente de la hoja, que es el que quedó
   abierto, en adelante. Un día queda asentado cuando entra una hora del día siguiente.

Cada hoja tiene su propia marca: el ts máximo y la fecha máxima. Si una corrida se
corta entre las dos escrituras, la siguiente completa lo que falte.

Configuración, por variables de entorno:
  HUB_URL             dirección del hub, por ejemplo http://hub.local
  SHEET_ID            ID de la planilla (lo que va entre /d/ y /edit en la URL)
  GOOGLE_CREDENTIALS  ruta al JSON de la cuenta de servicio, o el JSON mismo
                      (así lo recibe la GitHub Action, desde un secret)
  HUB_CLAVE           clave con la que se le confirma al hub que la carga terminó bien
"""

import json
import math
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException

import gspread
import pandas as pd
from gspread.utils import ValueInputOption, ValueRenderOption

# Argentina no tiene horario de verano desde 2009: UTC-3 fijo.
# Así no hace falta la base de zonas horarias, que Windows no trae.
ZONA = timezone(timedelta(hours=-3))
HORA_S = 3600

UMBRAL_CALOR = 27.0   # los mismos umbrales del LCD de la estación
UMBRAL_FRIO = 19.5

# Una hora representa lo que pasó solo si tiene suficientes muestras y están
# repartidas. La estación manda una cada 30 s: 120 en una hora completa.
MUESTRAS_MIN = 30
AGUJERO_MAX_S = 20 * 60   # un agujero de 20 minutos o más descarta la hora

COLUMNAS_HORA = ['ts', 'fecha_hora', 'fecha', 'hora',
                 'temp_prom', 'temp_min', 'temp_max',
                 'hum_prom', 'hum_min', 'hum_max', 'rocio', 'cant_muestras']
VALORES = COLUMNAS_HORA[4:-1]   # lo medido: sin fecha ni cantidad de muestras

COLUMNAS_DIA = ['fecha', 'temp_max', 'temp_min', 'amplitud', 'temp_prom',
                'hum_max', 'hum_min', 'hum_prom', 'rocio_prom',
                'horas_calor', 'horas_frio', 'horas_con_dato', 'cobertura_pct']

# Sheets guarda las fechas como días desde el 30/12/1899
ORIGEN_SHEETS = date(1899, 12, 30)


# ---------- Configuración ----------

def leer_config():
    faltan = [v for v in ('HUB_URL', 'SHEET_ID', 'GOOGLE_CREDENTIALS') if not os.environ.get(v)]
    if faltan:
        sys.exit('Faltan variables de entorno: ' + ', '.join(faltan))
    return (os.environ['HUB_URL'].rstrip('/'),
            os.environ['SHEET_ID'],
            os.environ['GOOGLE_CREDENTIALS'])


def conectar_google(credenciales):
    # Si empieza con "{" es el JSON mismo (GitHub Action); si no, una ruta (PC)
    if credenciales.lstrip().startswith('{'):
        return gspread.service_account_from_dict(json.loads(credenciales))
    return gspread.service_account(filename=credenciales)


# ---------- Hub ----------

def bajar(url, intentos=3):
    """Baja una URL como texto. Reintenta: la conexión a la casa puede cortarse."""
    for intento in range(1, intentos + 1):
        try:
            with urllib.request.urlopen(url, timeout=30) as respuesta:
                return respuesta.read().decode('utf-8')
        except (OSError, HTTPException) as error:   # HTTPException: respuesta cortada
            if intento == intentos:
                raise
            print(f'  intento {intento} falló ({error}); reintento en 5 s')
            time.sleep(5)


def leer_resumen(hub_url, desde):
    """Horas del hub con ts > desde. El CSV viene en décimas:
    ts, t_prom, t_min, t_max, h_prom, h_min, h_max (ts = inicio de la hora, UTC)."""
    texto = bajar(f'{hub_url}/resumen?desde={desde + 1}')
    filas = []
    for linea in texto.splitlines():
        partes = linea.strip().split(',')
        if len(partes) < 7 or not partes[0].isdigit():
            continue
        ts = int(partes[0])
        if ts <= desde:
            continue
        valores = [int(v) / 10 if v not in ('', '-') else None for v in partes[1:7]]
        filas.append([ts] + valores)
    return filas


def leer_muestras(hub_url, desde):
    """ts de las muestras del detalle (una cada 30 s) con ts >= desde.
    Una muestra sin temperatura o sin humedad no cuenta."""
    texto = bajar(f'{hub_url}/historial?desde={desde - 1}')
    marcas = []
    for linea in texto.splitlines():
        partes = linea.strip().split(',')
        if len(partes) >= 3 and partes[0].isdigit() and partes[1] and partes[2]:
            marcas.append(int(partes[0]))
    return marcas


def avisar_hub(hub_url, clave):
    """Le avisa al hub que la corrida terminó bien, para que lo muestre en su página.
    Es solo informativo: los datos ya están en la planilla, así que si el aviso falla
    se anota y la corrida termina bien igual."""
    pedido = urllib.request.Request(f'{hub_url}/sincronizado', data=b'', method='POST',
                                    headers={'X-Clave': clave})
    try:
        with urllib.request.urlopen(pedido, timeout=15):
            print('Aviso al hub: OK')
    except (OSError, HTTPException) as error:
        print(f'Aviso al hub: no se pudo ({error}). Los datos ya están en la planilla.')


# ---------- Validación de la hora ----------

def revisar_hora(inicio, marcas):
    """Decide si una hora es representativa, a partir de los ts de sus muestras.

    inicio: ts del comienzo de la hora. marcas: ts de las muestras.
    Devuelve (es_valida, cantidad de muestras, agujero más largo en segundos).
    El agujero se mide también contra los bordes de la hora: si faltan los
    primeros 40 minutos, eso es un agujero de 40 minutos."""
    fin = inicio + HORA_S
    dentro = sorted(ts for ts in marcas if inicio <= ts < fin)

    agujero = 0
    anterior = inicio
    for ts in dentro + [fin]:
        agujero = max(agujero, ts - anterior)
        anterior = ts

    es_valida = len(dentro) >= MUESTRAS_MIN and agujero < AGUJERO_MAX_S
    return es_valida, len(dentro), agujero


# ---------- Cálculos ----------

def punto_de_rocio(t, h):
    """Fórmula de Magnus. Con la temperatura y la humedad promedio de la hora."""
    if t is None or h is None or h <= 0:
        return None
    a, b = 17.62, 243.12
    gamma = math.log(h / 100) + a * t / (b + t)
    return round(b * gamma / (a - gamma), 1)


def fila_hora(ts, tp, tn, tx, hp, hn, hx):
    local = datetime.fromtimestamp(ts, ZONA)
    return [ts,
            local.strftime('%Y-%m-%d %H:%M'),
            local.strftime('%Y-%m-%d'),
            local.hour,
            tp, tn, tx, hp, hn, hx,
            punto_de_rocio(tp, hp)]


def tabla_horas(filas):
    """Filas [ts] + VALORES -> DataFrame numérico con fecha y hora
    locales armadas desde ts. Lo usan sync.py y verificar.py."""
    numeros = pd.DataFrame(filas, columns=['ts'] + VALORES)
    numeros = numeros.apply(pd.to_numeric, errors='coerce')   # celda vacía -> NaN
    local = pd.to_datetime(numeros['ts'], unit='s', utc=True).dt.tz_convert(ZONA)
    numeros['fecha'] = local.dt.strftime('%Y-%m-%d')
    numeros['hora'] = local.dt.hour
    return numeros


def calcular_por_dia(df, primero=None):
    """Resumen por día de las horas de df. primero: ts de la primera hora de toda la
    historia; hace falta cuando df trae solo los últimos días, para que un día al que
    le faltan las primeras horas no figure con cobertura completa."""
    df = df.copy()
    df['calor'] = df['temp_prom'] >= UMBRAL_CALOR
    df['frio'] = df['temp_prom'] < UMBRAL_FRIO
    dias = df.groupby('fecha').agg(
        temp_max=('temp_max', 'max'),
        temp_min=('temp_min', 'min'),
        temp_prom=('temp_prom', 'mean'),
        hum_max=('hum_max', 'max'),
        hum_min=('hum_min', 'min'),
        hum_prom=('hum_prom', 'mean'),
        rocio_prom=('rocio', 'mean'),
        horas_calor=('calor', 'sum'),
        horas_frio=('frio', 'sum'),
        horas_con_dato=('temp_prom', 'count'),
    ).reset_index()
    dias['amplitud'] = dias['temp_max'] - dias['temp_min']

    # Cobertura: horas con dato sobre las horas que podía haber. El primer día
    # arranca con el primer dato y el último termina en la última hora cerrada.
    if primero is None:
        primero = df['ts'].min()
    fin_datos = df['ts'].max() + HORA_S

    def horas_esperadas(fecha):
        inicio_dia = datetime.strptime(fecha, '%Y-%m-%d').replace(tzinfo=ZONA).timestamp()
        inicio = max(inicio_dia, primero)
        fin = min(inicio_dia + 24 * HORA_S, fin_datos)
        return max(1, round((fin - inicio) / HORA_S))

    dias['cobertura_pct'] = [100 * con / horas_esperadas(f)
                             for f, con in zip(dias['fecha'], dias['horas_con_dato'])]
    return dias[COLUMNAS_DIA].round(1)


# ---------- Carga incremental ----------

def armar_horas(resumen, marcas):
    """Filas nuevas de por_hora, ya validadas y con la cantidad de muestras al final.

    resumen: lo que devuelve leer_resumen(). marcas: lo que devuelve leer_muestras().
    La hora que no pasa la validación se asienta igual, con los valores vacíos:
    así la marca ts avanza y queda a la vista por qué falta.
    Si el hub tiene el resumen pero ya borró el detalle (lo guarda 14 días), no hay
    con qué validar: la hora queda como está y sin cantidad de muestras."""
    marcas_por_hora = {}
    for ts in marcas:
        marcas_por_hora.setdefault(ts - ts % HORA_S, []).append(ts)

    filas = []
    for ts, *valores in resumen:
        cantidad = None
        if ts in marcas_por_hora:
            es_valida, cantidad, _ = revisar_hora(ts, marcas_por_hora[ts])
            if not es_valida:
                valores = [None] * len(valores)
        filas.append(fila_hora(ts, *valores) + [cantidad])
    return filas


def inicio_del_dia(fecha):
    """ts de las 0:00 (hora local) de una fecha 'AAAA-MM-DD'."""
    return int(datetime.strptime(fecha, '%Y-%m-%d').replace(tzinfo=ZONA).timestamp())


# ---------- Planilla ----------

def hoja(planilla, nombre, encabezado):
    """Devuelve la hoja; si no existe la crea (o renombra la hoja vacía inicial)."""
    try:
        return planilla.worksheet(nombre)
    except gspread.WorksheetNotFound:
        pass
    primera = planilla.sheet1
    if primera.title in ('Hoja 1', 'Sheet1') and not primera.get_all_values():
        primera.update_title(nombre)
        ws = primera
    else:
        ws = planilla.add_worksheet(nombre, rows=100, cols=len(encabezado))
    ws.update(range_name='A1', values=[encabezado])
    return ws


def a_celdas(df):
    """DataFrame -> lista de filas para Sheets (NaN como celda vacía)."""
    filas = [list(df.columns)]
    for fila in df.itertuples(index=False):
        filas.append(['' if (isinstance(v, float) and math.isnan(v)) else v for v in fila])
    return filas


def completar_encabezado(ws, encabezado):
    """Agrega las columnas nuevas que le falten al final (por ejemplo, cant_muestras).
    Si las que ya están no son las esperadas, corta antes de escribir nada."""
    actual = ws.row_values(1)
    if actual == encabezado:
        return
    if actual != encabezado[:len(actual)]:
        sys.exit(f'El encabezado de {ws.title} no es el esperado: {actual}')
    if ws.col_count < len(encabezado):
        ws.add_cols(len(encabezado) - ws.col_count)
    ws.update(range_name='A1', values=[encabezado])


def leer_marcas(ws):
    """{valor: número de fila} de la primera columna (ts o fecha).
    Lo último asentado es el máximo: no importa en qué orden estén las filas."""
    columna = ws.col_values(1, value_render_option=ValueRenderOption.unformatted)
    return {valor: fila for fila, valor in enumerate(columna, start=1) if fila > 1 and valor != ''}


def fecha_texto(valor):
    """Fecha de por_dia: número de serie de Sheets o texto -> 'AAAA-MM-DD'."""
    if isinstance(valor, (int, float)):
        return (ORIGEN_SHEETS + timedelta(days=int(valor))).isoformat()
    return str(valor)


def agregar_horas(ws, filas):
    celdas = [['' if v is None else v for v in f] for f in filas]
    ws.append_rows(celdas, value_input_option=ValueInputOption.user_entered)


def leer_horas(ws, horas, desde):
    """Horas de por_hora con ts >= desde, como [ts] + VALORES. horas: {ts: fila}."""
    filas = [fila for ts, fila in horas.items() if ts >= desde]
    if not filas:
        return []
    leidas = ws.get(f'A{min(filas)}:K', value_render_option=ValueRenderOption.unformatted)
    completas = [f + [''] * (11 - len(f)) for f in leidas]   # Sheets recorta las vacías del final
    return sorted(f[:1] + f[4:] for f in completas if f[0] != '' and f[0] >= desde)


def escribir_dias(ws, dias, calculados):
    """Actualiza la fila de cada día que ya está y agrega los nuevos al final.
    dias: {fecha: fila}."""
    nuevos = []
    for celdas in a_celdas(calculados)[1:]:
        if celdas[0] in dias:
            ws.update(range_name=f'A{dias[celdas[0]]}', values=[celdas],
                      value_input_option=ValueInputOption.user_entered)
        else:
            nuevos.append(celdas)
    if nuevos:
        ws.append_rows(nuevos, value_input_option=ValueInputOption.user_entered)


# ---------- Corrida ----------

def sincronizar(hub_url, planilla):
    ws_hora = hoja(planilla, 'por_hora', COLUMNAS_HORA)
    ws_dia = hoja(planilla, 'por_dia', COLUMNAS_DIA)
    completar_encabezado(ws_hora, COLUMNAS_HORA)
    completar_encabezado(ws_dia, COLUMNAS_DIA)
    horas = leer_marcas(ws_hora)
    dias = {fecha_texto(valor): fila for valor, fila in leer_marcas(ws_dia).items()}

    # 1. por_hora: solo lo posterior a la última hora asentada
    resumen = leer_resumen(hub_url, max(horas, default=0))
    nuevas = []
    if resumen:
        nuevas = armar_horas(resumen, leer_muestras(hub_url, resumen[0][0]))
        agregar_horas(ws_hora, nuevas)
    todas = list(horas) + [f[0] for f in nuevas]
    if not todas:
        print('El hub no devolvió horas cerradas todavía.')
        return

    # 2. por_dia: desde el día que quedó abierto, que es el más reciente de la hoja
    abierto = inicio_del_dia(max(dias)) if dias else 0
    tramo = leer_horas(ws_hora, horas, abierto)
    ya_leidas = {f[0] for f in tramo}
    tramo += [f[:1] + f[4:-1] for f in nuevas if f[0] not in ya_leidas]
    escritos = 0
    if tramo:
        calculados = calcular_por_dia(tabla_horas(tramo), primero=min(todas))
        escribir_dias(ws_dia, dias, calculados)
        escritos = len(calculados)

    vacias = sum(1 for f in nuevas if f[-1] is not None and f[4] is None)
    ultima = datetime.fromtimestamp(max(todas), ZONA).strftime('%d/%m %H:%M')
    print(f'Horas nuevas: {len(nuevas)} (sin dato: {vacias}) · total: {len(todas)} · '
          f'última hora: {ultima} · días escritos: {escritos}')


def main():
    hub_url, sheet_id, credenciales = leer_config()
    sincronizar(hub_url, conectar_google(credenciales).open_by_key(sheet_id))
    clave = os.environ.get('HUB_CLAVE', '').strip()
    if clave:
        avisar_hub(hub_url, clave)


if __name__ == '__main__':
    main()
