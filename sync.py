"""Sincroniza el resumen por hora de la estación con una planilla de Google.

Carga incremental: lee de la planilla la última hora cargada (columna ts de
la hoja por_hora), le pide al hub solo las horas siguientes (/resumen?desde=)
y las agrega. Después recalcula con pandas las hojas por_dia y perfil_horario,
que se reescriben enteras en cada corrida.

Configuración, por variables de entorno:
  HUB_URL             dirección del hub, por ejemplo http://hub.local
  SHEET_ID            ID de la planilla (lo que va entre /d/ y /edit en la URL)
  GOOGLE_CREDENTIALS  ruta al JSON de la cuenta de servicio, o el JSON mismo
                      (así lo recibe la GitHub Action, desde un secret)
"""

import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone

import gspread
import pandas as pd
from gspread.utils import ValueInputOption, ValueRenderOption

# Argentina no tiene horario de verano desde 2009: UTC-3 fijo.
# Así no hace falta la base de zonas horarias, que Windows no trae.
ZONA = timezone(timedelta(hours=-3))
HORA_S = 3600

UMBRAL_CALOR = 27.0   # los mismos umbrales del LCD de la estación
UMBRAL_FRIO = 19.5

COLUMNAS_HORA = ['ts', 'fecha_hora', 'fecha', 'hora',
                 'temp_prom', 'temp_min', 'temp_max',
                 'hum_prom', 'hum_min', 'hum_max', 'rocio']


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
        except OSError as error:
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
    """Filas [ts, temp_prom, ..., rocio] -> DataFrame numérico con fecha y hora
    locales armadas desde ts. Lo usan sync.py y verificar.py."""
    numeros = pd.DataFrame(filas, columns=['ts'] + COLUMNAS_HORA[4:])
    numeros = numeros.apply(pd.to_numeric, errors='coerce')   # celda vacía -> NaN
    local = pd.to_datetime(numeros['ts'], unit='s', utc=True).dt.tz_convert(ZONA)
    numeros['fecha'] = local.dt.strftime('%Y-%m-%d')
    numeros['hora'] = local.dt.hour
    return numeros


def calcular_por_dia(df):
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
    primero = df['ts'].min()
    fin_datos = df['ts'].max() + HORA_S

    def horas_esperadas(fecha):
        inicio_dia = datetime.strptime(fecha, '%Y-%m-%d').replace(tzinfo=ZONA).timestamp()
        inicio = max(inicio_dia, primero)
        fin = min(inicio_dia + 24 * HORA_S, fin_datos)
        return max(1, round((fin - inicio) / HORA_S))

    dias['cobertura_pct'] = [100 * con / horas_esperadas(f)
                             for f, con in zip(dias['fecha'], dias['horas_con_dato'])]
    orden = ['fecha', 'temp_max', 'temp_min', 'amplitud', 'temp_prom',
             'hum_max', 'hum_min', 'hum_prom', 'rocio_prom',
             'horas_calor', 'horas_frio', 'horas_con_dato', 'cobertura_pct']
    return dias[orden].round(1)


def calcular_perfil(df):
    perfil = df.groupby('hora').agg(
        temp_prom=('temp_prom', 'mean'),
        hum_prom=('hum_prom', 'mean'),
        rocio_prom=('rocio', 'mean'),
        dias=('temp_prom', 'count'),
    ).reset_index()
    return perfil.round(1)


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


def reescribir(planilla, nombre, df):
    filas = a_celdas(df)
    ws = hoja(planilla, nombre, filas[0])
    ws.clear()
    ws.resize(rows=len(filas), cols=len(filas[0]))
    ws.update(range_name='A1', values=filas, value_input_option=ValueInputOption.user_entered)


def main():
    hub_url, sheet_id, credenciales = leer_config()
    planilla = conectar_google(credenciales).open_by_key(sheet_id)

    ws_hora = hoja(planilla, 'por_hora', COLUMNAS_HORA)
    existentes = ws_hora.get_all_values(value_render_option=ValueRenderOption.unformatted)[1:]
    ultimo_ts = max((int(f[0]) for f in existentes if f and f[0] != ''), default=0)

    nuevas = [fila_hora(*f) for f in leer_resumen(hub_url, ultimo_ts)]
    if nuevas:
        celdas = [['' if v is None else v for v in f] for f in nuevas]
        ws_hora.append_rows(celdas, value_input_option=ValueInputOption.user_entered)

    # Todas las horas (las que ya estaban más las nuevas) para los cálculos.
    # Las fechas se rearman desde ts: lo que devuelve Sheets en esas columnas
    # son números de serie, no texto.
    todas = [f[:1] + f[4:] for f in existentes] + [f[:1] + f[4:] for f in nuevas]
    if not todas:
        print('El hub no devolvió horas cerradas todavía.')
        return
    numeros = tabla_horas(todas)

    reescribir(planilla, 'por_dia', calcular_por_dia(numeros))
    reescribir(planilla, 'perfil_horario', calcular_perfil(numeros))

    ultima = datetime.fromtimestamp(int(numeros['ts'].max()), ZONA).strftime('%d/%m %H:%M')
    print(f'Horas nuevas: {len(nuevas)} · total: {len(numeros)} · última hora: {ultima}')


if __name__ == '__main__':
    main()
