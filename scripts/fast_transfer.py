#!/usr/bin/env python3
"""
Fast Share / Fast Trade (2026-10-23, pedido de Ale): hace UN share o UN trade desde una cuenta
XML hacia la Main, hablando directo con el servidor del juego a traves del bot nuevo
(ptcgp-capturedeluxe), sin MuMu ni needles.

No es interactivo: lo lanza fast-transfer.js y lee el progreso de stdout. Cada evento es una
linea "@@FT {json}"; todo lo demas es log crudo del motor.

Cancelar (boton Cancel de Discord): fast-transfer.js crea el archivo --stop-file. Apenas aparece,
se corta la espera en curso y se deshace lo empezado: trade abierto rechazado, solicitud de
amistad retirada y amistad borrada.

NUNCA escribe los JSON de cuentas (son de la herramienta de Kevin/Leanny): el historial lo
guarda bot.js en su propia tabla de transferencias.

Uso:
    python -X utf8 fast_transfer.py --engine-dir <ptcgp-capturedeluxe> --xml <cuenta.xml>
        --card-id PK_10_017410_00 --target 2549-7648-8483-0011 --mode share|trade
        [--proxy-file proxies.txt] [--stop-file <ruta>]
"""
import argparse
import json
import os
import re
import sys
import time


class Cancelado(Exception):
    pass


ESTADO = {"stop_file": "", "limpiando": False}


def cancelacion_pedida():
    return bool(ESTADO["stop_file"]) and os.path.exists(ESTADO["stop_file"])


def revisar_cancelacion():
    if not ESTADO["limpiando"] and cancelacion_pedida():
        raise Cancelado()


def dormir(segundos):
    """sleep en pedazos cortos para reaccionar rapido al Cancel."""
    fin = time.time() + segundos
    while True:
        revisar_cancelacion()
        resto = fin - time.time()
        if resto <= 0:
            return
        time.sleep(min(0.5, resto))


class _TiempoCancelable:
    """Reemplaza el modulo time dentro de auto_trade: sus esperas (amistad, trade) cortan al
    pedir Cancel. Todo lo demas pasa al time real."""
    def __getattr__(self, nombre):
        return getattr(time, nombre)

    def sleep(self, segundos):
        dormir(segundos)


def emitir(paso, estado, msg=""):
    print("@@FT " + json.dumps({"step": paso, "state": estado, "msg": msg}, ensure_ascii=False), flush=True)


def leer_credenciales(xml_path):
    texto = open(xml_path, encoding="utf-8", errors="ignore").read()
    cuenta = re.search(r'name="deviceAccount">([^<]+)<', texto)
    clave = re.search(r'name="devicePassword">([^<]+)<', texto)
    if not cuenta or not clave:
        raise ValueError("deviceAccount/devicePassword not found in the XML")
    return cuenta.group(1).strip(), clave.group(1).strip()


def error_legible(err):
    """Traduce los errores conocidos del motor a una causa corta para Discord."""
    s = str(err or "")
    if "datetime is out of alignment" in s:
        return "PC clock is out of sync — turn on automatic time in Windows"
    if "PERMISSION_DENIED" in s or "403" in s:
        return "IP temporarily blocked by the game — wait ~5 min or use a proxy"
    if "Connection refused" in s or "9090" in s:
        return "Tunnel is not running (port 9090)"
    return s[:300] or "unknown error"


def deshacer(at, sess, pid):
    """Cancel: deja la cuenta como estaba antes de empezar."""
    ESTADO["limpiando"] = True
    emitir("cancel", "start", "Undoing what was started…")
    hecho = []
    try:
        # Rechaza el trade abierto, solo si de verdad habia uno.
        r = sess.get_trade()
        ts = r.get("trade_state") if r.get("success") else None
        if ts is not None and getattr(getattr(ts, "trade_session", None), "session_id", ""):
            at.cleanup_stale_sessions(sess)
            hecho.append("open trade closed")
    except Exception:
        pass
    if pid:
        try:
            sess.cancel_sent_friend_requests([pid])
            hecho.append("friend request withdrawn")
        except Exception:
            pass
        try:
            if at.is_friend(sess, pid):
                at.unfriend(sess, pid)
                hecho.append("unfriended")
        except Exception:
            pass
    emitir("cancel", "ok", ", ".join(hecho) or "nothing to undo")


LIMITE_AMIGOS = 90  # el juego deja 99; con margen para la solicitud a la Main


def _pids(items):
    """player_id de cada amigo / solicitud (como fr_cleanup.py del bot de Miguel)."""
    out = set()
    for it in items or []:
        pid = getattr(it, "player_id", "") or ""
        if not pid:
            inner = getattr(it, "player", None)
            pid = getattr(inner, "player_id", "") or ""
        if pid:
            out.add(pid)
    return out


def limpiar_amigos_si_hace_falta(sess, pid_main):
    """Limpiar amigos (2026-10-24): si la cuenta esta casi llena de amigos y solicitudes enviadas,
    se borran (menos la Main) antes de mandar la solicitud, para que el trade no falle por el limite."""
    try:
        fl = sess.get_friend_list()
        if not fl.get("success"):
            return
        amigos = _pids(fl.get("friends")) - {pid_main}
        enviadas = _pids(fl.get("sent_requests")) - {pid_main}
        if len(amigos) + len(enviadas) < LIMITE_AMIGOS:
            return
        if enviadas:
            sess.cancel_sent_friend_requests(sorted(enviadas))
        if amigos:
            sess.delete_friends(sorted(amigos))
        emitir("friend_request", "start", f"cleaned {len(amigos)} friends and {len(enviadas)} pending requests")
    except Exception:
        pass  # si no se puede limpiar, se intenta igual


# (Ale 2026-12-03) {card_id: [expansion_id, ...]} de las copias (card_stocks[].expansion_ids). Las cartas
# reimpresas (Mega Blaziken ex PK_10_011180_00 esta en B1 y B4b) se rechazaban con INTERNAL: el Share
# mandaba la carta sin expansion_id (CardInstance campo 3).
EXPANSIONES = {}
SETS_DE_CARTA = {}   # {card_id: [set, ...]} de la base del motor (si la cuenta no dice la expansion)
# (Ale 2026-12-15) Marcos de carta (borde dorado): {card_id: [frame_id, ...]}. El juego los manda en el campo 20
# de player_resources ({1: card_id, 2: "GOLD_FRAME_100010", 3: amount}), que nuestro pb2 no conoce.
MARCOS = {}


def _campos_pb(datos):
    """Lee un mensaje protobuf crudo: [(campo, valor)] (bytes para length-delimited, int para varint)."""
    i, out = 0, []

    def varint():
        nonlocal i
        v, sh = 0, 0
        while True:
            b = datos[i]; i += 1
            v |= (b & 0x7F) << sh; sh += 7
            if b < 0x80:
                return v
    while i < len(datos):
        tag = varint()
        campo, tipo = tag >> 3, tag & 7
        if tipo == 0:
            out.append((campo, varint()))
        elif tipo == 2:
            n = varint(); out.append((campo, datos[i:i + n])); i += n
        elif tipo == 1:
            i += 8
        elif tipo == 5:
            i += 4
        else:
            break
    return out


def anotar_marcos(player_resources):
    try:
        for campo, val in _campos_pb(player_resources.SerializeToString()):
            if campo != 20 or not isinstance(val, (bytes, bytearray)):
                continue
            f = dict(_campos_pb(val))
            cid, marco = f.get(1, b"").decode("utf-8", "ignore"), f.get(2, b"").decode("utf-8", "ignore")
            if cid and marco:
                MARCOS.setdefault(cid, []).append(marco)
    except Exception as e:
        print(f"  [Gold] could not read card frames: {e}", flush=True)


def marco_dorado(card_id):
    marcos = MARCOS.get(card_id) or []
    return next((m for m in marcos if m.startswith("GOLD_FRAME")), None) or next((m for m in marcos if "GOLD" in m.upper()), None)


def poner_marco(sess, frame_id):
    """Agrega card_frame (campo 5 de CardInstance: {1: card_id, 2: frame_id}) a la oferta del trade.
    Probado 2026-12-15: el Bidoof de Ale_Cast_177_3 llego con borde dorado a la Main de Ale."""
    def campo(n, b):
        largo, v = b"", len(b)
        while True:
            largo += bytes([(v & 0x7F) | (0x80 if v > 0x7F else 0)]); v >>= 7
            if not v:
                break
        return bytes([(n << 3) | 2]) + largo + b
    original = sess._call

    def call_con_marco(metodo, req, resp_class):
        if metodo.endswith("Trade/SubmitProposalV2"):
            cid = req.trade_submission.card_id.encode()
            datos = req.trade_submission.SerializeToString() + campo(5, campo(1, cid) + campo(2, frame_id.encode()))
            req.trade_submission.Clear()
            req.trade_submission.MergeFromString(datos)
            print(f"  [Gold] offering {cid.decode()} with frame {frame_id}", flush=True)
        return original(metodo, req, resp_class)
    sess._call = call_con_marco


RUTA_UUID_MAINS = os.path.join("reports", "main_player_ids.json")   # cwd = carpeta del motor


def _digitos(fid):
    return "".join(c for c in str(fid or "") if c.isdigit())


def _upstash(*cmd):
    """(Ale 2026-12-04) Los player_id de los Mains se comparten entre hosts (hash zenith:main_pid en Upstash),
    asi un host que nunca encontro ese Main tambien lo tiene. 1 comando por uso, sin red = None."""
    url, tok = os.environ.get("LINK_REDIS_URL", ""), os.environ.get("LINK_REDIS_TOKEN", "")
    if not url or not tok:
        return None
    try:
        import urllib.request
        req = urllib.request.Request(url.rstrip("/"), data=json.dumps(list(cmd)).encode(),
                                     headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=8).read()).get("result")
    except Exception:
        return None


def uuid_main_guardado(fid, compartido=True):
    try:
        pid = json.load(open(RUTA_UUID_MAINS, encoding="utf-8")).get(_digitos(fid))
    except Exception:
        pid = None
    if not pid and compartido:
        pid = _upstash("HGET", "zenith:main_pid", _digitos(fid))
    return pid


def guardar_uuid_main(fid, pid):
    d = _digitos(fid)
    if len(d) != 16 or not pid or uuid_main_guardado(d, compartido=False) == pid:
        return
    _upstash("HSET", "zenith:main_pid", d, pid)
    try:
        datos = json.load(open(RUTA_UUID_MAINS, encoding="utf-8")) if os.path.isfile(RUTA_UUID_MAINS) else {}
        datos[d] = pid
        os.makedirs(os.path.dirname(RUTA_UUID_MAINS), exist_ok=True)
        json.dump(datos, open(RUTA_UUID_MAINS, "w", encoding="utf-8"), indent=1)
    except Exception as e:
        print(f"  [Friend] could not save the Main's player_id: {e}", flush=True)


# (Ale 2026-12-05, luizmont) Si el juego responde ABORTED al leer las cartas Y al buscar el Main, la
# cuenta que envia esta bloqueada: la solicitud "sale" pero nunca llega al Main. Se avisa enseguida.
LECTURA_ABORTED = False


def idiomas_de_cartas(sess):
    """{card_id: [lang, ...]} con los idiomas de las copias que la cuenta tiene de verdad
    (PlayerResources/SyncV1 paginado -> card_stocks[].language_tags; amount 0 = 1 copia, como
    card_amount). Ordenado: mas copias primero."""
    mapa = {}
    try:
        from engine.takasho.schema.lettuce_server.player_api import player_resources_sync_v1_pb2 as ps
        cursor = ""
        for _ in range(50):
            resp = sess._call(
                "/takasho.schema.lettuce_server.player_api.PlayerResources/SyncV1",
                ps.PlayerResourcesSyncV1.Types.Request(cursor=cursor),
                ps.PlayerResourcesSyncV1.Types.Response,
            )
            anotar_marcos(resp.player_resources)
            for st in resp.player_resources.card_stocks:
                tags = sorted(((int(t.lang), max(1, int(t.amount))) for t in st.language_tags), key=lambda x: -x[1])
                if tags:
                    mapa[st.card_id] = [l for l, _ in tags]
                exps = [str(x) for x in getattr(st, "expansion_ids", []) if str(x)]
                if exps:
                    EXPANSIONES[st.card_id] = exps
            if not resp.has_next:
                break
            cursor = resp.next_cursor
    except Exception as e:
        print(f"  [Lang] could not read card languages: {e}", flush=True)
        if "ABORTED" in str(e):
            global LECTURA_ABORTED
            LECTURA_ABORTED = True
    return mapa


def usar_idioma_de_la_cuenta(at, sess):
    """Idioma de la carta. El motor ofrece/comparte siempre en ingles (lang=2) y el juego rechaza
    el trade (ABORTED 4008) si la copia es de otro idioma.
    - 2026-10-24: se usaba el idioma del juego de la cuenta.
    - 2026-11-10: no alcanza -- la cuenta bd1118 de creeeder91 tiene el juego en ingles pero sus
      cartas en espanol (Cyrus/Mimikyu fallaban con 4008, a mano funcionaba). Ahora se usa el idioma
      de la copia que la cuenta tiene de esa carta; si no se sabe, el del juego."""
    try:
        lang_juego = int(sess.get_player_settings().get("language_type") or 0)
    except Exception:
        lang_juego = 0
    por_carta = idiomas_de_cartas(sess)

    def idioma(card_id):
        langs = por_carta.get(card_id) or []
        if lang_juego > 0 and lang_juego in langs:
            return lang_juego
        if langs:
            return langs[0]
        return lang_juego if lang_juego > 0 else 2

    original = sess.submit_trade_proposal

    def submit_con_idioma(*args, **kw):
        card_id = kw.get("card_id") or (args[1] if len(args) > 1 else "")
        kw["lang"] = idioma(card_id)
        print(f"  [Lang] offering {card_id} in language {kw['lang']}", flush=True)
        return original(*args, **kw)

    sess.submit_trade_proposal = submit_con_idioma
    if lang_juego > 0 and lang_juego != 2:
        at.LANG_ENUM = dict(at.LANG_ENUM, EN=lang_juego)  # run_share_flow pide "EN" fijo
        print(f"  [Lang] account language {lang_juego} (not EN)", flush=True)

    # (Ale 2026-11-25, Charizard de Nico: Share ABORTED) El Share tambien tiene que ir en el idioma de la
    # COPIA, no solo en el del juego (mismo caso que el trade del 2026-11-10).
    share_orig = at.share_card

    # (Ale 2026-12-03, Mega Blaziken ex de Nico: Share INTERNAL en espanol, 7 de 8 fallaban en lang 7 y en
    # ingles salian 60 de 61) Si el juego rechaza el Share, se reintenta en los otros idiomas de la copia y
    # despues en ingles. Rechazado = no se mando nada, asi que reintentar no duplica la carta.
    def share_con_idioma(sess_, receiver_player_id, card_id, lang_code="EN", log_fn=print):
        copias = por_carta.get(card_id) or []
        langs = []
        for l in [idioma(card_id)] + copias + [2]:
            if l and l not in langs:
                langs.append(l)
        exps = EXPANSIONES.get(card_id) or []
        if not exps and len(SETS_DE_CARTA.get(card_id) or []) > 1:
            exps = list(SETS_DE_CARTA[card_id])   # reimpresa: se prueba cada expansion (la original primero)
        print(f"  [Lang] copy languages of {card_id}: {copias or 'unknown'} · expansions: {exps or 'unknown'}", flush=True)
        # Primero con la expansion de la copia (como el juego), despues sin ella (como antes).
        intentos = [(e, l) for e in (exps + [None]) for l in langs][:8]
        antes, armar_orig = at.LANG_ENUM, at.build_give_card_execute_bytes
        res = None
        try:
            for n, (exp, lang) in enumerate(intentos):
                if n:
                    print(f"  [Lang] share rejected - retrying", flush=True)
                print(f"  [Lang] sharing {card_id} in language {lang}, expansion {exp or '-'}", flush=True)
                at.LANG_ENUM = dict(antes, EN=lang)

                def armar(receiver_player_id, card_id, lang=2, priority_area=True, _exp=exp):
                    datos = armar_orig(receiver_player_id, card_id, lang=lang, priority_area=priority_area)
                    if not _exp:
                        return datos
                    carta = at._pb_str(1, card_id) + at._pb_uint(2, lang) + at._pb_str(3, _exp)
                    stats = at._pb_uint(200, 1 if priority_area else 0)
                    return at._pb_str(100, receiver_player_id) + at._pb_msg(200, carta) + at._pb_msg(300, stats)
                at.build_give_card_execute_bytes = armar
                res = share_orig(sess_, receiver_player_id=receiver_player_id, card_id=card_id, lang_code="EN", log_fn=log_fn)
                if res.get("success") or not re.search(r"INTERNAL|ABORTED", str(res.get("error", ""))):
                    return res
            return res
        finally:
            at.LANG_ENUM, at.build_give_card_execute_bytes = antes, armar_orig

    at.share_card = share_con_idioma


def cargar_cartas(at):
    """(Ale 2026-12-16, cy/Arcade: "AttributeError: 'str' object has no attribute 'get'") La base de cartas nueva de
    Lean (cards.json que paso wr98) es un diccionario {card_id: {set, rarity, name, IllustrationID, CollectionNumber}};
    la vieja era una lista [{set, number, rarity, name, image}]. load_card_database() del motor solo entiende la lista:
    aca se aceptan las dos y se devuelve siempre la lista vieja (con "image" para extract_card_id)."""
    cartas, vistos = [], set()
    for rutas in (at.CARD_DB_PATHS, getattr(at, "CARD_EXTRA_DB_PATHS", [])):
        ruta = next((r for r in rutas if os.path.isfile(r)), None)
        if not ruta:
            continue
        try:
            with open(ruta, "r", encoding="utf-8") as f:
                crudo = json.load(f)
        except Exception as e:
            print(f"[CardDB] could not read {ruta}: {e}", flush=True)
            continue
        if isinstance(crudo, dict) and isinstance(crudo.get("cards"), list):
            crudo = crudo["cards"]
        if isinstance(crudo, dict):
            filas = []
            for cid, v in crudo.items():
                if isinstance(v, (list, tuple)) and len(v) >= 3:
                    v = {"set": v[0], "rarity": v[1], "name": v[2]}
                if not isinstance(v, dict):
                    continue
                filas.append({"set": v.get("set") or v.get("ExpansionID") or "", "number": v.get("number") or v.get("CollectionNumber") or 0,
                              "rarity": v.get("rarity") or "", "name": v.get("name") or cid, "image": f"c{cid}.webp"})
            crudo = filas
        for c in crudo if isinstance(crudo, list) else []:
            if not isinstance(c, dict):
                continue
            clave = (c.get("set", ""), c.get("number", 0), c.get("rarity", ""), c.get("image", ""))
            if clave not in vistos:
                vistos.add(clave)
                cartas.append(c)
        print(f"[CardDB] {len(cartas)} cards so far from {ruta}", flush=True)
    try:
        at._get_rarities()
    except Exception:
        pass
    return cartas


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--engine-dir", required=True)
    p.add_argument("--xml", required=True)
    p.add_argument("--card-id", default="")
    # Trades masivos (2026-10-24, god packs): varias cartas separadas por coma, un solo login y una
    # sola amistad; cada trade igual lo acepta la Main en el juego.
    p.add_argument("--card-ids", default="")
    p.add_argument("--target", required=True)
    p.add_argument("--mode", choices=["share", "trade"], required=True)
    p.add_argument("--proxy-file", default="")
    p.add_argument("--backup-proxy-file", default="", help="proxies del host: respaldo si el juego bloquea la IP al entrar")
    p.add_argument("--stop-file", default="")
    p.add_argument("--gold-frame", action="store_true", help="mandar la carta con su borde dorado (si la cuenta lo tiene)")
    a = p.parse_args()
    ESTADO["stop_file"] = a.stop_file

    os.chdir(a.engine_dir)
    sys.path.insert(0, a.engine_dir)
    sys.path.insert(0, os.path.join(a.engine_dir, "engine"))
    import auto_trade as at
    at.time = _TiempoCancelable()

    # run_trade() informa todo con print(): se intercepta para convertir sus lineas en pasos.
    print_real = print
    # "motivo": la ultima linea de error que imprimio run_trade (no lo devuelve; solo lo imprime).
    estado_trade = {"esperando": False, "motivo": ""}

    def print_trade(*args, **kw):
        linea = " ".join(str(x) for x in args)
        print_real(linea, flush=True)
        if ESTADO["limpiando"]:
            return
        if "[Trade]" in linea and any(x in linea for x in ("✗", "⚠", "error", "Error", "failed", "Failed", "not enough", "insufficient")):
            estado_trade["motivo"] = linea.split("[Trade]", 1)[-1].replace("✗", "").replace("⚠", "").strip()[:200]
        if "requires" in linea and "shiny dust" in linea:
            estado_trade["costo"] = linea.split("[Trade]", 1)[-1].strip()[:120]
        if "No trade power" in linea:
            ESTADO["sin_energia"] = True
            emitir("offer", "error", "This account has no trade energy left (1 per day, max 5)")
        elif "not in tradeable friends" in linea:
            emitir("offer", "error", "Your Main is not in this account's tradeable friends list")
        elif "Proposal sent" in linea:
            emitir("offer", "ok")
            emitir("trade_accept", "wait", "Offer a card from your Main and accept the trade")
            estado_trade["esperando"] = True
        elif "✓ Accepted!" in linea and estado_trade["esperando"]:
            emitir("trade_accept", "ok")
            emitir("confirm", "start")
        elif "cancelled" in linea.lower() or "rejected" in linea.lower():
            emitir("trade_accept", "error", "The trade was cancelled or rejected")
        elif "Timed out" in linea:
            emitir("trade_accept", "error", "Timed out waiting for the trade")
    at.print = print_trade

    if a.proxy_file:
        at.load_proxy_list(a.proxy_file)

    # Carta: nombre, rareza y costo de Shinedust desde la base del motor.
    db = cargar_cartas(at)
    for c in db:   # cartas reimpresas: en que expansiones esta cada carta (B1 y B4b para Mega Blaziken ex)
        cid = at.extract_card_id(c.get("image", ""))
        if cid and c.get("set") and c["set"] not in SETS_DE_CARTA.setdefault(cid, []):
            SETS_DE_CARTA[cid].append(c["set"])

    def info_carta(card_id):
        info = next((c for c in db if at.extract_card_id(c.get("image", "")) == card_id), None)
        rar = ((info or {}).get("rarity", "") or "").upper()
        return {
            "card_id": card_id,
            "name": (info or {}).get("name", card_id),
            "set": (info or {}).get("set", ""),
            "rarity": rar or "?",
            "trade_price": at.get_trade_price(rar) if rar else 0,
        }

    cartas = [c.strip() for c in (a.card_ids or a.card_id).split(",") if c.strip()]
    if not cartas:
        emitir("login", "error", "No card given")
        return 1
    card_info = info_carta(cartas[0])
    rareza = card_info["rarity"] if card_info["rarity"] != "?" else ""
    if a.mode == "share" and rareza and not at.is_shareable(rareza):
        emitir("login", "error", f"Rarity {rareza} can't be shared (only 1◇–4◇)")
        return 1

    try:
        cuenta, clave = leer_credenciales(a.xml)
    except Exception as e:
        emitir("login", "error", f"Bad XML: {e}")
        return 1

    if cancelacion_pedida():
        emitir("cancel", "ok", "nothing to undo")
        return 2
    emitir("login", "start")
    # (Ale 2026-11-07) Si el juego bloquea la IP del host AL ENTRAR, se reintenta el login por 1-2 proxies
    # del host. Solo el login: todavia no se mando ninguna carta, asi que nunca se repite un trade.
    import respaldo_proxy as rp
    plan = rp.intentos(rp.cargar(a.backup_proxy_file))
    sess = None
    for n_intento, proxy in enumerate(plan):
        try:
            if n_intento:
                print("[proxy] blocked - logging in through another proxy", flush=True)
            sess = at.login_bot(cuenta, clave, proxy_url=proxy, max_retries=1 if proxy else 3)
            break
        except Cancelado:
            emitir("cancel", "ok", "nothing to undo")
            return 2
        except Exception as e:
            if rp.ip_bloqueada(e) and n_intento < len(plan) - 1:
                continue
            emitir("login", "error", error_legible(e))
            return 1
    emitir("login", "ok", getattr(sess, "nickname", "") or "")
    usar_idioma_de_la_cuenta(at, sess)
    if a.gold_frame:
        marco = marco_dorado(cartas[0])
        if not marco:
            # Antes de la amistad: no hay nada que deshacer. El bot prueba con la siguiente cuenta.
            emitir("gold", "none", "This account doesn't have the gold version of this card")
            print_real("@@FT_RESULT " + json.dumps({"success": False, "no_gold": True}), flush=True)
            return 3
        emitir("gold", "ok", marco)
        poner_marco(sess, marco)

    pid = None
    try:
        revisar_cancelacion()
        try:
            at.cleanup_stale_sessions(sess)
        except Cancelado:
            raise
        except Exception:
            pass

        try:
            pid = at.resolve_player_id(sess, a.target)
            guardar_uuid_main(a.target, pid)
        except Cancelado:
            raise
        except Exception as e:
            # (Ale 2026-12-04, luizmont) Friend/SearchV1 a veces responde ABORTED desde algunas cuentas aunque
            # el ID existe (desde otra cuenta si lo encuentra): se usa el player_id que ya se encontro antes.
            if LECTURA_ABORTED and "ABORTED" in str(e):
                emitir("friend_request", "error",
                       "The game is blocking this account (ABORTED on everything), so the friend request "
                       "would never reach your Main. Try again with a different account that has this card.")
                return 1
            pid = uuid_main_guardado(a.target)
            if not pid:
                emitir("friend_request", "error", f"Could not find your Main: {error_legible(e)}")
                return 1
            print(f"  [Friend] search failed - using the saved player_id of this Main", flush=True)

        # Amistad: solicitud + espera a que la Main acepte (5 min, igual que el motor).
        emitir("friend_request", "start")
        try:
            if at.is_friend(sess, pid):
                emitir("friend_request", "ok", "already friends")
                emitir("accept", "ok")
            else:
                limpiar_amigos_si_hace_falta(sess, pid)
                sess.send_friend_requests([pid])
                emitir("friend_request", "ok")
                emitir("accept", "wait", "Accept the friend request on your Main")
                inicio = time.time()
                aceptada = False
                while time.time() - inicio < at.FRIEND_POLL_TIMEOUT:
                    dormir(at.FRIEND_POLL_INTERVAL)
                    if at.is_friend(sess, pid):
                        aceptada = True
                        break
                if not aceptada:
                    emitir("accept", "error", "Your Main didn't accept the friend request in 5 min")
                    deshacer(at, sess, pid)
                    return 1
                emitir("accept", "ok")
        except Cancelado:
            raise
        except Exception as e:
            emitir("friend_request", "error", error_legible(e))
            return 1
        dormir(5)

        exito = False
        recibida = ""
        if a.mode == "share":
            emitir("share", "start")
            try:
                r = at.run_share_flow(sess, pid, card_info, log_fn=lambda m: print_real(m, flush=True))
                exito = bool(r.get("success"))
                if exito:
                    emitir("share", "ok")
                else:
                    err = str(r.get("error") or "")
                    if err.startswith("quota/limit") or "already" in err.lower():
                        emitir("share", "error", "Your Main already received a share today (1 per day)")
                    elif "ABORTED" in err:
                        # (Ale 2026-11-25, Nico) El juego responde ABORTED sin detalle cuando la Main ya
                        # recibio un Share hoy (Pikachu ex 15:58 UTC, despues 3 Charizard ABORTED).
                        emitir("share", "error", "Your Main already received a Share today (1 per day) — try again after the daily reset")
                    elif err.startswith("feature locked"):
                        emitir("share", "error", "Share is locked on this account (it may be too new)")
                    else:
                        emitir("share", "error", error_legible(err))
            except Cancelado:
                raise
            except Exception as e:
                emitir("share", "error", error_legible(e))
        else:
            resultados = []
            for n, card_id in enumerate(cartas):
                card_info = info_carta(card_id)
                estado_trade["esperando"] = False
                if len(cartas) > 1:
                    if n > 0:
                        dormir(5)
                    emitir("card", "start", card_id)
                ok_carta = False
                recibida = ""
                estado_trade["motivo"] = ""
                estado_trade["costo"] = ""
                emitir("offer", "start")
                try:
                    outcome = at.run_trade(sess, pid, card_info)
                    ok_carta = bool(outcome and outcome.get("success"))
                    if ok_carta:
                        try:
                            resp = outcome.get("response")
                            recibida = getattr(resp.outcome, "card_id", "") or "" if resp and resp.outcome else ""
                        except Exception:
                            recibida = ""
                        emitir("confirm", "ok", recibida)
                        try:
                            dormir(2)
                            at.send_thanks(sess, pid)
                        except Cancelado:
                            pass  # el trade ya se hizo: no hay nada que deshacer
                        except Exception:
                            pass
                    elif estado_trade["esperando"]:
                        emitir("confirm", "error", estado_trade["motivo"] or "Trade did not complete")
                    else:
                        # El motivo real del motor (por ejemplo, sin Shinedust para el costo del trade).
                        motivo = estado_trade["motivo"] or "Could not send the trade offer"
                        if estado_trade.get("costo") and "dust" not in motivo.lower():
                            motivo += f" ({estado_trade['costo']})"
                        emitir("offer", "error", motivo)
                except Cancelado:
                    raise
                except Exception as e:
                    emitir("offer", "error", error_legible(e))
                resultados.append({"card": card_id, "ok": ok_carta, "received": recibida})
                if len(cartas) > 1:
                    emitir("card", "ok" if ok_carta else "error", f"{card_id}|{recibida}")
                if not ok_carta and ESTADO.get("sin_energia"):
                    break  # sin energia de trade no tiene sentido seguir con las demas
            exito = any(r["ok"] for r in resultados)
            ESTADO["resultados"] = resultados
    except Cancelado:
        deshacer(at, sess, pid)
        print_real("@@FT_RESULT " + json.dumps({"success": False, "cancelled": True}), flush=True)
        return 2

    # Cierre normal: quitar la amistad (tambien si el share/trade fallo).
    ESTADO["limpiando"] = True
    emitir("unfriend", "start")
    try:
        time.sleep(2)
        at.unfriend(sess, pid)
        emitir("unfriend", "ok")
    except Exception as e:
        emitir("unfriend", "error", error_legible(e))

    print_real("@@FT_RESULT " + json.dumps({"success": exito, "received": recibida, "results": ESTADO.get("resultados", [])}), flush=True)
    return 0 if exito else 1


if __name__ == "__main__":
    sys.exit(main())
