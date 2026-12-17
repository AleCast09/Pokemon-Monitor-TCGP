# -*- coding: utf-8 -*-
"""Scan gold cards (Ale 2026-12-15): entra a varias cuentas, una por una, y dice cuales tienen cartas con
BORDE DORADO. Solo lee (login + PlayerResources/SyncV1): no manda solicitudes ni toca nada.

Uso: gold_scan.py --engine-dir <motor> --list <archivo: nombre.xml<TAB>ruta por linea> [--proxy-file] [--backup-proxy-file] [--stop-file]
Salida: una linea "@@GS {json}" por cuenta ({xml, cards} o {xml, error}) y "@@GS_END {json}" al final.
Si Nintendo responde 429 (demasiados logins) se corta todo: seguir solo empeora el bloqueo.
"""
import argparse
import json
import os
import random
import sys
import time


def emitir(prefijo, datos):
    print(prefijo + " " + json.dumps(datos, ensure_ascii=False), flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--engine-dir", required=True)
    p.add_argument("--list", required=True)
    p.add_argument("--proxy-file", default="")
    p.add_argument("--backup-proxy-file", default="")
    p.add_argument("--stop-file", default="")
    a = p.parse_args()

    aqui = os.path.dirname(os.path.abspath(__file__))
    os.chdir(a.engine_dir)
    sys.path.insert(0, a.engine_dir)
    sys.path.insert(0, os.path.join(a.engine_dir, "engine"))
    sys.path.insert(0, aqui)
    import auto_trade as at
    import fast_transfer as ft
    import respaldo_proxy as rp

    cuentas = []
    for linea in open(a.list, encoding="utf-8"):
        if "\t" in linea:
            nombre, ruta = linea.rstrip("\r\n").split("\t", 1)
            cuentas.append((nombre, ruta))

    plan = rp.intentos(rp.cargar(a.backup_proxy_file))
    revisadas = con_oro = 0
    corte = ""
    for n, (nombre, ruta) in enumerate(cuentas):
        if a.stop_file and os.path.exists(a.stop_file):
            corte = "stopped"
            break
        if n:
            time.sleep(random.uniform(3.0, 5.0))   # espaciado: nada de rafagas de logins
        try:
            cuenta, clave = ft.leer_credenciales(ruta)
        except Exception as e:
            emitir("@@GS", {"xml": nombre, "error": f"bad XML: {e}"})
            continue
        sess = None
        error = ""
        for i, proxy in enumerate(plan):
            try:
                sess = at.login_bot(cuenta, clave, proxy_url=proxy, max_retries=1 if proxy else 2)
                break
            except Exception as e:
                error = str(e)
                if rp.ip_bloqueada(e) and i < len(plan) - 1:
                    continue
                break
        if sess is None:
            if "429" in error:
                emitir("@@GS", {"xml": nombre, "error": "Nintendo is limiting logins (429)"})
                corte = "429"
                break
            emitir("@@GS", {"xml": nombre, "error": ft.error_legible(error)})
            continue
        ft.MARCOS.clear()
        ft.idiomas_de_cartas(sess)   # PlayerResources/SyncV1 paginado; anota los marcos en ft.MARCOS
        cartas = [cid for cid in ft.MARCOS if ft.marco_dorado(cid)]
        revisadas += 1
        con_oro += 1 if cartas else 0
        emitir("@@GS", {"xml": nombre, "cards": cartas})
    emitir("@@GS_END", {"checked": revisadas, "with_gold": con_oro, "cut": corte})
    return 0


if __name__ == "__main__":
    sys.exit(main())
