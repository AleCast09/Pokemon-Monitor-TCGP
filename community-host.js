// Turno de host en la comunidad (2026-10-24, plan de Ale: cada host con SU propio bot -- Pokedex! de
// Ale, el bot de wr98, el de un tercero -- y nadie comparte su token).
//
// Todos los hosts estan en Zenith Rise con su bot, pero solo uno tiene el turno: el candado vive en
// Upstash (LINK_REDIS_*), el activo lo renueva cada 30 s y si se apaga, a los ~90 s lo toma otro.
//   - En espera: el bot borra SUS comandos de la comunidad y no contesta nada ahi (en el resto de los
//     servers, por ejemplo el privado de cada uno, sigue igual que siempre).
//   - Al tomar el turno: registra sus comandos y vuelve a publicar los paneles de los canales con sus
//     propios webhooks (los botones de un panel solo los atiende el bot que lo publico), borrando los
//     del bot anterior.
'use strict';
const os = require('os');
const comunidad = require('./community.js');

const CLAVE = 'zenith:host';
// Turno cada 60 s con candado de 3 min (antes 30 s / 90 s: la mitad de los pedidos a Upstash).
const VIDA_MS = 180 * 1000;
const CADA_MS = 60 * 1000;
// Fijo por PC (no por arranque): si el bot se reinicia, recupera su turno al instante.
const YO = String(process.env.HOST_NAME || os.hostname()).trim();

const SCRIPT_TOMAR = `local v = redis.call('GET', KEYS[1])
if (not v) or v == ARGV[1] then redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2]) return 1 end
return 0`;
const SCRIPT_SOLTAR = `if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end return 0`;

let activo = false;
let iniciado = false;
let alTomar = async () => {};
let alSoltar = async () => {};
let vueltas = 0;
let arranque = 0, yaTuveTurno = false, recuperado = false;   // HOST_PRINCIPAL
let estadoPropio = async () => ({});
let alPanel = async () => {};
let alControl = async () => {};

// Panel de hosts (2026-10-24, pedido de Ale: saber que PC host esta prendida y cual atiende): cada host
// anota su estado en Upstash (hash zenith:hosts) en cada ciclo; el que tiene el turno arma el panel.
const CLAVE_HOSTS = 'zenith:hosts';

const configurado = () => comunidad.hayComunidad() && !!process.env.LINK_REDIS_URL && !!process.env.LINK_REDIS_TOKEN;

// Cuota de Upstash (2026-11-09: el plan gratis, 500k pedidos al mes, se acabo el dia 9). Las lecturas se
// guardan 5 min en memoria: muchas partes leen lo mismo cada 20-60 s en cada host. Una escritura a una
// clave borra lo guardado de esa clave, asi este host siempre ve lo que el mismo escribio.
const LECTURAS = new Set(['GET', 'HGET', 'HGETALL', 'MGET', 'LRANGE', 'LLEN']);
const LECTURA_MS = 5 * 60 * 1000;
const leidas = new Map();
async function redis(...comando) {
    const op = String(comando[0]).toUpperCase();
    if (LECTURAS.has(op)) {
        const k = JSON.stringify(comando), g = leidas.get(k);
        if (g && Date.now() - g.t < LECTURA_MS) return g.v;
        const v = await redisDirecto(...comando);
        leidas.set(k, { t: Date.now(), v });
        return v;
    }
    const clave = String(op === 'EVAL' ? comando[3] : comando[1]);
    for (const k of leidas.keys()) if (JSON.parse(k).slice(1).map(String).includes(clave)) leidas.delete(k);
    return redisDirecto(...comando);
}
async function redisDirecto(...comando) {
    const r = await fetch(process.env.LINK_REDIS_URL.replace(/\/+$/, ''), {
        method: 'POST',
        headers: { Authorization: `Bearer ${process.env.LINK_REDIS_TOKEN}`, 'Content-Type': 'application/json' },
        body: JSON.stringify(comando),
        signal: AbortSignal.timeout(10000)
    });
    const j = await r.json();
    if (j.error) throw new Error(j.error);
    return j.result;
}

// Sin candado configurado (un solo host, como era antes) este host siempre tiene el turno.
function esActivo() {
    return !configurado() || activo;
}

async function ciclo() {
    let mio;
    try {
        mio = (await redis('EVAL', SCRIPT_TOMAR, '1', CLAVE, YO, String(VIDA_MS))) === 1;
    } catch (e) {
        console.error(`⚠️ Community host turn: Upstash not answering (${e.message}) — keeping the current state.`);
        return;
    }
    if (mio && !activo) {
        activo = true;
        console.log(`👑 ${YO} has the community turn — publishing commands and panels.`);
        await alTomar().catch(e => console.error('❌ Taking the community turn:', e?.message || e));
        refrescarControl();
    } else if (!mio && activo) {
        activo = false;
        console.log(`🔁 Another host has the community turn — ${YO} goes on standby.`);
        await alSoltar().catch(e => console.error('❌ Leaving the community turn:', e?.message || e));
        refrescarControl();
    } else if (!mio && !iniciado) {
        const actual = await redis('GET', CLAVE).catch(() => null);
        console.log(`⏸️ Community standby — ${actual || 'another host'} has the turn.`);
        // Comandos que quedaron de antes (se apago sin soltarlos): fuera, asi no aparecen repetidos.
        await alSoltar().catch(() => {});
    }
    if (!iniciado) arranque = Date.now();
    iniciado = true;
    if (activo) yaTuveTurno = true;
    // HOST_PRINCIPAL (Ale 2026-11-19): la PC de Ale se reinicio / PM2 se cayo 2 veces y el turno quedo en otro
    // host todo el dia (los /farm corrian en su PC). El host principal lo recupera UNA vez por arranque, a los
    // 3 min (ya estable). Si despues se lo quitan (vigilante del enlace o "Hand over"), no insiste.
    if (!activo && !yaTuveTurno && !recuperado && /^(1|true|si|yes)$/i.test(String(process.env.HOST_PRINCIPAL || ''))
        && Date.now() - arranque >= 3 * 60 * 1000) {
        recuperado = true;
        try {
            await redis('SET', CLAVE, YO, 'PX', String(VIDA_MS));
            console.log(`👑 ${YO} is the main host — taking the community turn back.`);
            setTimeout(() => ciclo().catch(() => {}), 2000);
        } catch (e) { console.error('⚠️ Could not take the turn back:', e?.message || e); }
    }
    // Estado cada 3 min y panel cada 4 min (la cuota gratis de Upstash es de 500k consultas al mes).
    vueltas++;
    if (vueltas % 3 !== 1) return;
    try {
        const estado = await estadoPropio();
        await redis('HSET', CLAVE_HOSTS, YO, JSON.stringify({ ...estado, nombre: YO, turno: activo, ts: Date.now() }));
    } catch (e) { /* el panel no es critico */ }
    if (activo && vueltas % 4 === 1) {
        try { await alPanel(await hostsConocidos()); } catch (e) { console.error('DEBUG: panel de hosts:', e?.message || e); }
    }
    if (vueltas % 4 === 1) refrescarControl();
}

// ---- Cambio de host a mano (2026-10-25, pedido de Ale: "si se va la luz, que el otro pueda tomar el rol
// con un click"). Cada host tiene su propio mensaje con botones en el canal de hosts (lo publica SU bot,
// asi funciona aunque el otro este apagado): en espera "Take the turn", con el turno "Hand over to X".
function refrescarControl() {
    hostsConocidos().then(h => alControl(h, activo)).catch(e => console.error('DEBUG: control de host:', e?.message || e));
}

// Tomar el turno ya, sin esperar a que venza el del otro. Si el otro sigue prendido, en su proximo
// ciclo (<= 30 s) ve que ya no es suyo y se pasa a espera solo.
async function tomarTurnoYa() {
    await redis('SET', CLAVE, YO, 'PX', String(VIDA_MS));
    ciclo().catch(() => {});
}

// Ceder el turno a otro host prendido: el candado pasa a su nombre y lo toma en su proximo ciclo.
async function cederTurnoA(nombre) {
    if (!activo || !nombre || nombre === YO) return false;
    await redis('SET', CLAVE, String(nombre), 'PX', String(VIDA_MS));
    ciclo().catch(() => {});
    return true;
}

// Donde esta el mensaje de control de cada host (hash zenith:hosts_ctrl, campo = nombre del host).
const controlGuardado = async () => { try { return JSON.parse(await redis('HGET', 'zenith:hosts_ctrl', YO) || 'null'); } catch (e) { return null; } };
const guardarControl = (dato) => redis('HSET', 'zenith:hosts_ctrl', YO, JSON.stringify(dato)).catch(() => {});

// Hosts que alguna vez se anotaron (los que no aparecen hace mas de 30 dias se olvidan).
async function hostsConocidos() {
    const plano = await redis('HGETALL', CLAVE_HOSTS) || [];
    const lista = [];
    for (let i = 0; i + 1 < plano.length; i += 2) {
        try {
            const h = JSON.parse(plano[i + 1]);
            if (Date.now() - (h.ts || 0) > 30 * 24 * 60 * 60 * 1000) { redis('HDEL', CLAVE_HOSTS, plano[i]).catch(() => {}); continue; }
            lista.push({ ...h, enLinea: Date.now() - (h.ts || 0) < 10 * 60 * 1000 });
        } catch (e) { /* entrada rota */ }
    }
    return lista.sort((a, b) => (b.turno && b.enLinea) - (a.turno && a.enLinea) || b.enLinea - a.enLinea || (b.ts || 0) - (a.ts || 0));
}

// El mensaje del panel lo puede haber dejado otro bot: se guarda donde esta para borrarlo al cambiar.
let _panel;   // undefined = todavia no se leyo de Upstash
const panelGuardado = async () => {
    if (_panel === undefined) { try { _panel = JSON.parse(await redis('GET', 'zenith:hosts_msg') || 'null'); } catch (e) { return null; } }
    return _panel;
};
const guardarPanel = (dato) => { _panel = dato; return redis('SET', 'zenith:hosts_msg', JSON.stringify(dato)).catch(() => {}); };

// Paneles publicados (2026-10-25, bug real: al cambiar de host se borro el historial de los canales).
// Antes se borraba todo mensaje con botones de otro bot en los ultimos 50 de cada canal, y eso incluia
// los resultados de /card, Shinedust, Fast Farm... Ahora cada host anota aca SUS paneles (los mensajes
// de interfaz que mantiene) y al tomar el turno se borran solo esos, los del otro bot.
const CLAVE_PANELES = 'zenith:paneles';
const anotarPanel = (msgId, canalId, botId) => configurado() && msgId && canalId
    ? redis('HSET', CLAVE_PANELES, String(msgId), JSON.stringify({ c: String(canalId), b: String(botId) })).catch(() => {}) : Promise.resolve();
async function panelesDeOtros(botId) {
    if (!configurado()) return [];
    const plano = await redis('HGETALL', CLAVE_PANELES).catch(() => []) || [];
    const lista = [];
    for (let i = 0; i + 1 < plano.length; i += 2) {
        try { const p = JSON.parse(plano[i + 1]); if (p.b !== String(botId)) lista.push({ msg: plano[i], canal: p.c }); } catch (e) { /* entrada rota */ }
    }
    return lista;
}
const olvidarPanel = (msgId) => configurado() ? redis('HDEL', CLAVE_PANELES, String(msgId)).catch(() => {}) : Promise.resolve();

// ---- GP farm Online/Offline (2026-10-31, pedido de Ale) ----
// Cada host marca si esta haciendo reroll (boton en su mensaje de control). Los hosts Online se reparten
// la bolsa de proxies y las cuentas que prestan los miembros: uno solo se lleva todo, dos mitad y mitad.
// Hash zenith:reroll, campo = nombre del host, valor { online, ts }. Cuenta solo si la PC esta prendida.
const CLAVE_REROLL = 'zenith:reroll';

// modo = "Run Mode" del panel GP ("godpack" | "packs-only"): las cuentas se reparten solo entre los hosts
// del MISMO modo (Ale 2026-11-06: uno en Only Pack y otro en GP farm no deben partirse las mismas cuentas).
async function marcarReroll(online, modo = 'godpack') {
    if (online) await redis('HSET', CLAVE_REROLL, YO, JSON.stringify({ online: true, ts: Date.now(), modo: modo || 'godpack' }));
    else await redis('HDEL', CLAVE_REROLL, YO);
}

// Nombres de los hosts Online para reroll y con la PC prendida, en orden fijo (igual en todos los hosts).
// modo (opcional): solo los hosts en ese modo (un host viejo, sin modo, cuenta como "godpack").
async function hostsReroll(modo = null) {
    if (!configurado()) return [];
    const plano = await redis('HGETALL', CLAVE_REROLL) || [];
    const prendidos = new Set((await hostsConocidos()).filter(h => h.enLinea).map(h => h.nombre));
    const lista = [];
    for (let i = 0; i + 1 < plano.length; i += 2) {
        if (!prendidos.has(plano[i])) continue;
        let suModo = 'godpack';
        try { suModo = JSON.parse(plano[i + 1]).modo || 'godpack'; } catch (e) { /* viejo */ }
        if (!modo || suModo === modo) lista.push(plano[i]);
    }
    return lista.sort();
}

// La parte de ESTE host: { i, n, hosts } (i-esimo de n hosts Online), o null si no esta Online.
async function parteReroll(modo = null) {
    const hosts = await hostsReroll(modo);
    const i = hosts.indexOf(YO);
    return i < 0 ? null : { i, n: hosts.length, hosts };
}

// Al apagarse bien (pm2 stop, cerrar), borra sus comandos y suelta el turno para que otro lo tome ya.
async function salir() {
    // Tope duro (2026-10-30): si soltar el turno se cuelga (Discord/Upstash lentos), el proceso
    // quedaba vivo, pm2 no lograba matarlo en Windows y cada restart dejaba una copia vieja del bot
    // contestando comandos con el codigo anterior. 6 s < kill-timeout de pm2 (8 s).
    setTimeout(() => process.exit(0), 6000).unref();
    // (Ale 2026-11-15: "no me quites el host, cada rato lo haces") Reinicio a proposito: quien reinicia deja el
    // archivo .reiniciando (de menos de 2 min) y el turno NO se suelta; el candado dura 90 s y al volver
    // (SCRIPT_TOMAR acepta al mismo dueño) este host lo retoma, sin que otro lo agarre en el medio.
    let reinicio = false;
    try {
        const marca = require('path').join(__dirname, '.reiniciando');
        reinicio = Date.now() - require('fs').statSync(marca).mtimeMs < 2 * 60 * 1000;
        require('fs').unlinkSync(marca);
    } catch (e) { /* no hay marca: apagado normal */ }
    if (activo && reinicio) console.log(`🔁 Restarting — ${YO} keeps the community turn.`);
    if (activo && !reinicio) {
        await alSoltar().catch(() => {});
        await redis('EVAL', SCRIPT_SOLTAR, '1', CLAVE, YO).catch(() => {});
    }
    process.exit(0);
}

// opciones.alTomar / opciones.alSoltar: lo que hace el bot al ganar o perder el turno.
async function iniciar(opciones) {
    if (!configurado()) return;
    alTomar = opciones.alTomar || alTomar;
    alSoltar = opciones.alSoltar || alSoltar;
    estadoPropio = opciones.estado || estadoPropio;
    alPanel = opciones.panel || alPanel;
    alControl = opciones.control || alControl;
    process.on('SIGINT', salir);
    process.on('SIGTERM', salir);
    // En Windows pm2 stop no manda SIGINT: con --shutdown-with-message manda este aviso (2026-10-25,
    // bug real: tras pm2 stop los comandos del bot quedaban y no respondian).
    process.on('message', (m) => { if (m === 'shutdown') salir(); });
    await ciclo();
    setInterval(ciclo, CADA_MS);
}

// Miembros que prestan cuentas al GP farm (2026-11-01): lo escribe el host del turno con cada panel, para
// LatiasBot (wr98). Clave zenith:miembros = JSON { discordId: { monitorLink, lent, ready, ts } }.
// true solo para el PRIMER host que anota esta clave en `segundos` (SET NX EX): un aviso por evento
// aunque lo detecten varios hosts a la vez.
// Cuentas prestadas probablemente baneadas (2026-11-06, Ale): hash zenith:baneadas, campo "discordId|archivo.xml".
// Las comparten los 3 hosts: ninguno la vuelve a abrir y el Monitor Link del dueño la marca "Banned?".
async function marcarBaneada(discordId, archivo) {
    if (!configurado()) return;
    await redis('HSET', 'zenith:baneadas', `${discordId}|${archivo}`, String(Date.now()));
}
// Con fecha: [{ dueno, archivo, ts }] (resumen diario de cuentas baneadas, Ale 2026-11-13).
async function baneadasConFecha() {
    if (!configurado()) return [];
    const plano = await redis('HGETALL', 'zenith:baneadas').catch(() => []) || [];
    const out = [];
    for (let i = 0; i < plano.length; i += 2) {
        const [dueno, ...resto] = String(plano[i]).split('|');
        out.push({ dueno, archivo: resto.join('|'), ts: Number(plano[i + 1]) || 0 });
    }
    return out;
}
// (Ale 2026-12-16, tana) Quitar de la lista campos marcados por error ("abierta en otro lado" no es ban).
async function quitarBaneadas(campos) {
    if (!configurado() || !campos.length) return 0;
    return Number(await redis('HDEL', 'zenith:baneadas', ...campos)) || 0;
}
async function baneadas() {
    if (!configurado()) return new Set();
    const plano = await redis('HGETALL', 'zenith:baneadas').catch(() => []) || [];
    const s = new Set();
    for (let i = 0; i < plano.length; i += 2) s.add(plano[i]);
    return s;
}

// Webhook de God Packs de la comunidad (2026-11-06, Ale): lo carga el staff desde 🔒-hosts y cada host lo usa
// cuando el "God Pack Hit Webhook URL" de su panel esta vacio. Vive solo en Upstash (nunca en el repo).
async function guardarWebhookGp(url) {
    if (!configurado()) return false;
    await redis('SET', 'zenith:gp_webhook', String(url || ''));
    return true;
}
async function webhookGp() {
    if (!configurado()) return '';
    try { return String(await redis('GET', 'zenith:gp_webhook') || ''); } catch (e) { return ''; }
}

// God Packs de todos los hosts (Ale 2026-11-09): cada host sube los suyos y el God Pack UI de todos los ve.
// Lista zenith:gp_hits, lo mas nuevo primero, se guardan los ultimos 1000.
const CLAVE_GP_HITS = 'zenith:gp_hits';
// zenith:gp_hits_old = los God Packs de antes (cargados una vez de los foros de KyuremBot,
// scripts/gp-backfill-discord.js). Cada lista tiene un contador (_v): los hosts solo la bajan si cambio.
async function subirGodPacks(lista) {
    if (!configurado() || !lista.length) return false;
    await redis('LPUSH', CLAVE_GP_HITS, ...lista.map(h => JSON.stringify({ ...h, host: YO })));
    await redis('LTRIM', CLAVE_GP_HITS, '0', '999');
    await redis('INCR', `${CLAVE_GP_HITS}_v`);
    return true;
}
// Cartas con BORDE DORADO por cuenta (Ale 2026-12-15). Hash zenith:gold_frames, campo "<dueno>|<archivo xml>"
// (dueno vacio = cuenta propia del host) -> {c: [card_id], ts, h: host}. Solo se guardan las cuentas que tienen
// alguna; una cuenta revisada sin doradas se borra. Lo llenan el GP farm (inject.py) y el boton Scan.
const CLAVE_DORADAS = 'zenith:gold_frames';
async function guardarDoradas(lista) {
    if (!configurado() || !lista?.length) return false;
    const poner = [], quitar = [];
    for (const x of lista) {
        const campo = `${x.o || ''}|${String(x.xml || '').toLowerCase()}`;
        if (!x.xml) continue;
        if (x.c?.length) poner.push(campo, JSON.stringify({ c: x.c, ts: x.ts || Date.now(), h: YO }));
        else quitar.push(campo);
    }
    if (poner.length) await redis('HSET', CLAVE_DORADAS, ...poner);
    if (quitar.length) await redis('HDEL', CLAVE_DORADAS, ...quitar);
    return true;
}
// {campo: {c, ts, h}} de toda la comunidad (lectura guardada 5 min, como las demas).
async function doradasTodas() {
    if (!configurado()) return {};
    const plano = await redis('HGETALL', CLAVE_DORADAS) || [];
    const out = {};
    for (let i = 0; i + 1 < plano.length; i += 2) { try { out[plano[i]] = JSON.parse(plano[i + 1]); } catch (e) { /* nada */ } }
    return out;
}

async function versionesGodPacks() {
    if (!configurado()) return null;
    const [nuevos, viejos] = await redis('MGET', `${CLAVE_GP_HITS}_v`, 'zenith:gp_hits_old_v') || [];
    // (2026-11-09) Un host con codigo viejo sube sin sumar el contador: tambien cuenta cuantos hay.
    const cuantos = await redis('LLEN', CLAVE_GP_HITS).catch(() => 0);
    return { nuevos: `${nuevos || 0}:${cuantos || 0}`, viejos: String(viejos || 0) };
}
async function godPacksComunidad(viejos = false) {
    if (!configurado()) return null;
    const plano = await redis('LRANGE', viejos ? 'zenith:gp_hits_old' : CLAVE_GP_HITS, '0', viejos ? '-1' : '999') || [];
    return plano.map(t => { try { return JSON.parse(t); } catch (e) { return null; } }).filter(Boolean);
}

// Canal "all god packs" (all-god-packs.js): hasta donde se publico ('ts') y el ultimo resumen diario ('recap'),
// compartido por los hosts asi un cambio de turno no repite avisos. Sin valor: lee; con valor: guarda.
async function marcaAllGp(clave, valor) {
    if (!configurado()) return null;
    const k = `zenith:allgp_${String(clave).replace(/[^a-z]/g, '')}`;
    if (valor === undefined) return await redis('GET', k);
    await redis('SET', k, String(valor));
    return valor;
}

// Ultima version publicada para los hosts ({ version, commit, ... } de zenith:release), cacheada 60 s.
let _release = { ts: 0, valor: null };
async function ultimaRelease() {
    if (!configurado()) return null;
    if (Date.now() - _release.ts < 60 * 1000) return _release.valor;
    _release.ts = Date.now();
    try { _release.valor = JSON.parse(await redis('GET', 'zenith:release') || 'null'); } catch (e) { /* sin red */ }
    return _release.valor;
}
// "dev"/commit (host de Ale, corre del repo) o la version publicada: ¿es la ultima?
function estaAlDia(version, release) {
    if (!version || !release) return null;
    return version === release.version || (release.commit && version === release.commit);
}

async function primeraVez(clave, segundos) {
    if (!configurado()) return true;
    try { return (await redis('SET', clave, '1', 'NX', 'EX', String(segundos))) === 'OK'; } catch (e) { return false; }
}

// Bloqueados del GP farm (Ale 2026-11-16, "Who's rerolling"): hash zenith:bloqueados, campo = ID del juego
// (16 digitos) -> JSON { by, name, ts }. Los 3 hosts dejan de mandarle solicitudes (inject.py lee
// reports/blocked_ids.json que escribe reroll-comunidad.js).
const CLAVE_BLOQUEADOS = 'zenith:bloqueados';
async function bloqueados() {
    if (!configurado()) return new Map();
    const plano = await redis('HGETALL', CLAVE_BLOQUEADOS).catch(() => []) || [];
    const m = new Map();
    for (let i = 0; i < plano.length; i += 2) { let d = {}; try { d = JSON.parse(plano[i + 1]); } catch (e) { /* viejo */ } m.set(String(plano[i]), d); }
    return m;
}
async function bloquear(id, datos = {}) {
    if (!configurado()) return false;
    await redis('HSET', CLAVE_BLOQUEADOS, String(id), JSON.stringify({ ...datos, ts: Date.now() }));
    return true;
}
async function desbloquear(id) {
    if (!configurado()) return false;
    await redis('HDEL', CLAVE_BLOQUEADOS, String(id));
    return true;
}

const anotarMiembros = (registro) => configurado()
    ? redis('SET', 'zenith:miembros', JSON.stringify(registro)).catch(() => {}) : Promise.resolve();

// ---- /farm compartido entre hosts (Ale 2026-11-20: "cuando mi bot muere, mata los procesos de los demas") ---------
// Cada /farm en curso queda en zenith:farm_jobs (hash: discordId -> {host, ts, tipo, packId, hechas, sobres, ...}) y
// sus cuentas ya terminadas en zenith:farm_done:<id> (set, 2 dias). Si el host se cae, pierde internet o el turno, el
// host del turno lo retoma y sigue desde donde quedo. host '' = libre (lo toma el del turno enseguida).
const CLAVE_FARM = 'zenith:farm_jobs';
const claveFarmHechas = (id) => `zenith:farm_done:${id}`;
const SCRIPT_FARM_ANOTAR = `redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
if #ARGV > 2 then redis.call('SADD', KEYS[2], unpack(ARGV, 3)) end
redis.call('EXPIRE', KEYS[2], 172800)
return 1`;
// Borra el /farm solo si sigue siendo de este host (si otro lo retomo, no se toca).
const SCRIPT_FARM_BORRAR = `local v = redis.call('HGET', KEYS[1], ARGV[1])
if v and string.find(v, ARGV[2], 1, true) then redis.call('HDEL', KEYS[1], ARGV[1]) redis.call('DEL', KEYS[2]) return 1 end
return 0`;
async function farmAnotar(id, datos, hechas = [], host = YO) {
    if (!configurado()) return;
    const { id: _id, host: _h, ts: _t, ...resto } = datos || {};
    await redisDirecto('EVAL', SCRIPT_FARM_ANOTAR, '2', CLAVE_FARM, claveFarmHechas(id), String(id),
        JSON.stringify({ ...resto, host, ts: host ? Date.now() : 0 }), ...hechas.map(String));
}
async function farmTrabajos() {
    if (!configurado()) return [];
    const plano = await redisDirecto('HGETALL', CLAVE_FARM) || [];
    const out = [];
    for (let i = 0; i + 1 < plano.length; i += 2) {
        try { out.push({ ...JSON.parse(plano[i + 1]), id: String(plano[i]) }); } catch (e) { /* entrada rota */ }
    }
    return out;
}
async function farmHechas(id) {
    if (!configurado()) return [];
    return await redisDirecto('SMEMBERS', claveFarmHechas(id)) || [];
}
async function farmDueno(id) {
    if (!configurado()) return null;
    try { return JSON.parse(await redisDirecto('HGET', CLAVE_FARM, String(id)) || 'null')?.host ?? null; } catch (e) { return null; }
}
async function farmTerminar(id) {
    if (!configurado()) return;
    await redisDirecto('EVAL', SCRIPT_FARM_BORRAR, '2', CLAVE_FARM, claveFarmHechas(id), String(id), `"host":${JSON.stringify(YO)}`);
}

module.exports = { iniciar, esActivo, nombre: () => YO, panelGuardado, guardarPanel, anotarPanel, panelesDeOtros, olvidarPanel,
    farmAnotar, farmTrabajos, farmHechas, farmDueno, farmTerminar,
    tomarTurnoYa, cederTurnoA, controlGuardado, guardarControl, refrescarControl, marcarReroll, hostsReroll, parteReroll, anotarMiembros, primeraVez, marcarBaneada, quitarBaneadas, baneadas, baneadasConFecha, guardarWebhookGp, webhookGp, ultimaRelease, estaAlDia,
    subirGodPacks, godPacksComunidad, versionesGodPacks, guardarDoradas, doradasTodas, marcaAllGp, hostsConocidos, bloqueados, bloquear, desbloquear };
