"""
Extrator de frames — envia um vídeo (ou cola um link) e recebe os quadros num ZIP.

- Trecho por minutagem (ex.: de 2:30 até 5:00)
- Modos: todos os frames, N frames por segundo, ou resumo com N frames igualmente espaçados
- Pausar, continuar e cancelar durante o processamento
- O processamento roda em segundo plano; a página só acompanha e retoma se a conexão cair

Rodar localmente:
  pip install flask yt-dlp   (e ter o ffmpeg instalado)
  python app.py  ->  http://localhost:5000
"""

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path

from flask import Flask, jsonify, request, send_file

try:
    import yt_dlp
except ImportError:
    raise SystemExit("Falta o yt-dlp. Rode: pip install yt-dlp")

if not shutil.which("ffmpeg"):
    raise SystemExit("Falta o ffmpeg. Instale e tente de novo.")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 310 * 1024 * 1024

BASE = Path(tempfile.gettempdir()) / "extrator_jobs"
BASE.mkdir(exist_ok=True)
JOBS = {}       # estado público de cada trabalho (vai para a página)
CTRL = {}       # controle interno: processo do ffmpeg, eventos de pausa/cancelar
LOCK = threading.Lock()
MANTER_POR = 2 * 3600
MAX_RESUMO = 5000
ATIVAS = ("na fila", "baixando", "separando", "compactando", "pausado")


class Cancelado(Exception):
    pass


def num(v):
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def tempo(v):
    """'2:30' -> 150, '1:02:03' -> 3723, '150' -> 150, '2:30.5' -> 150.5. Vazio -> None."""
    v = (v or "").strip().replace(",", ".")
    if not v:
        return None
    try:
        partes = [float(p) for p in v.split(":")]
    except ValueError:
        raise ValueError(f"Não entendi o tempo \"{v}\". Use minutos:segundos, como 2:30.")
    s = 0.0
    for p in partes:
        s = s * 60 + p
    if s < 0:
        raise ValueError("O tempo não pode ser negativo.")
    return s


def mmss(s):
    s = max(0, s or 0)
    h, r = divmod(int(round(s)), 3600)
    m, x = divmod(r, 60)
    return f"{h}:{m:02d}:{x:02d}" if h else f"{m}:{x:02d}"


def upd(jid, **kw):
    with LOCK:
        if jid in JOBS:
            JOBS[jid].update(kw)


def limpar_antigos():
    while True:
        time.sleep(600)
        agora = time.time()
        with LOCK:
            velhos = [k for k, j in JOBS.items() if agora - j["criado"] > MANTER_POR and j["fase"] not in ATIVAS]
            for k in velhos:
                JOBS.pop(k, None)
                CTRL.pop(k, None)
        for k in velhos:
            shutil.rmtree(BASE / k, ignore_errors=True)


threading.Thread(target=limpar_antigos, daemon=True).start()


def sondar(video):
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate,r_frame_rate,nb_frames:format=duration",
             "-of", "json", str(video)],
            capture_output=True, text=True, timeout=60)
        d = json.loads(r.stdout or "{}")
        st = (d.get("streams") or [{}])[0]
        dur = float((d.get("format") or {}).get("duration") or 0)

        def fr(s):
            try:
                a, b = s.split("/")
                return float(a) / float(b) if float(b) else 0
            except Exception:
                return 0
        fps = fr(st.get("avg_frame_rate", "0/0")) or fr(st.get("r_frame_rate", "0/0")) or 30
        nb = int(st.get("nb_frames") or 0)
        return dur, fps, nb
    except Exception:
        return 0, 30, 0


def esperar_se_pausado(jid):
    """Bloqueia enquanto estiver pausado; levanta Cancelado se cancelarem."""
    c = CTRL[jid]
    if c["cancelar"].is_set():
        raise Cancelado()
    if not c["rodando"].is_set():
        t0 = time.time()
        c["rodando"].wait()
        with LOCK:
            j = JOBS[jid]
            j["inicio_fase"] = j.get("inicio_fase", time.time()) + (time.time() - t0)
    if c["cancelar"].is_set():
        raise Cancelado()


def processar(jid, video, url, opts):
    pasta = BASE / jid
    c = CTRL[jid]
    try:
        titulo = opts["titulo"]

        # 1) Baixar do link, se for o caso
        if url:
            upd(jid, fase="baixando", msg="Baixando o vídeo do link…", pct=0)
            q = opts["q"]
            altura = "" if q == "best" else f"[height<={q}]"

            def gancho(d):
                if c["cancelar"].is_set():
                    raise Cancelado()
                if d.get("status") == "downloading":
                    tot = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    if tot:
                        upd(jid, pct=round(d.get("downloaded_bytes", 0) / tot * 100, 1),
                            msg=f"Baixando o vídeo do link… {d.get('downloaded_bytes',0)/1048576:.1f} de {tot/1048576:.1f} MB")

            ydl_opts = {
                "outtmpl": str(pasta / "video.%(ext)s"),
                "format": f"bestvideo{altura}/best{altura}/best",
                "noplaylist": True, "quiet": True, "no_warnings": True,
                "progress_hooks": [gancho],
            }
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
            except Cancelado:
                raise
            except Exception as e:
                if c["cancelar"].is_set():
                    raise Cancelado()
                t = str(e)
                if "not a bot" in t or "Sign in" in t:
                    raise RuntimeError("Esse site (provavelmente o YouTube) bloqueou o download pelo servidor. "
                                       "Baixe o vídeo no seu aparelho e use a aba \"Enviar arquivo\".")
                if "Unsupported URL" in t:
                    raise RuntimeError("Não encontrei nenhum vídeo nesse link.")
                raise RuntimeError("Não consegui baixar um vídeo desse link. Tente outro link ou envie o arquivo.")
            vids = [p for p in pasta.iterdir() if p.name.startswith("video.") and not p.name.endswith(".part")]
            if not vids:
                raise RuntimeError("Nenhum vídeo foi baixado desse link.")
            video = vids[0]
            titulo = (info or {}).get("title") or titulo

        nome = "".join(ch if ch.isalnum() or ch in " -_" else "_" for ch in titulo).strip()[:60] or "video"
        upd(jid, nome=nome)

        # 2) Trecho e quantidade de frames
        dur, fps_orig, nb = sondar(video)
        ini = opts["ini"] or 0.0
        fim = opts["fim"]
        if dur:
            if ini >= dur:
                raise RuntimeError(f"O início ({mmss(ini)}) passa do fim do vídeo ({mmss(dur)}).")
            fim = min(fim, dur) if fim else dur
        if not fim:
            raise RuntimeError("Não consegui descobrir a duração do vídeo. Preencha o campo \"Fim\".")
        if fim <= ini:
            raise RuntimeError("O fim do trecho precisa ser depois do início.")
        trecho = fim - ini
        modo = opts["modo"]

        out = pasta / "frames"
        out.mkdir(exist_ok=True)
        fmt = opts["fmt"]
        escala = []
        if opts["larg"]:
            escala = [f"scale='min({int(opts['larg'])},iw)':-2"]
        qual = ["-q:v", "2"] if fmt == "jpg" else []
        faixa = f"de {mmss(ini)} até {mmss(fim)}"

        if modo == "resumo":
            # 3a) Resumo: N frames igualmente espaçados — busca direta em cada ponto
            n = int(opts["qtd"])
            pad = len(str(n))
            upd(jid, fase="separando", total=n, feitos=0, pct=0, inicio_fase=time.time(),
                msg=f"Resumo: {n} frames igualmente espaçados, {faixa} (1 a cada {trecho/n:.2f} s)")
            for i in range(n):
                esperar_se_pausado(jid)
                t = ini + (i + 0.5) * trecho / n
                marca = mmss(t).replace(":", "m") + "s"
                cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{t:.3f}", "-i", str(video),
                       "-frames:v", "1"]
                if escala:
                    cmd += ["-vf", escala[0]]
                cmd += qual + ["-y", str(out / f"{nome}_{i+1:0{pad}d}_{marca}.{fmt}")]
                subprocess.run(cmd, capture_output=True)
                upd(jid, feitos=i + 1, pct=round((i + 1) / n * 100, 1))
        else:
            # 3b) Todos os frames ou N por segundo — ffmpeg contínuo, com pausa via sinal
            fps = opts["fps"] if modo == "fps" else None
            if fps:
                total = max(1, int(trecho * fps))
            elif nb and ini == 0 and abs(fim - dur) < 0.05:
                total = nb
            else:
                total = max(1, int(trecho * fps_orig))
            upd(jid, fase="separando", total=total, feitos=0, pct=0, inicio_fase=time.time(),
                msg=(f"{fps:g} frame(s) por segundo, {faixa}" if fps else f"Todos os frames, {faixa}"))
            cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", "-progress", "pipe:1"]
            if ini:
                cmd += ["-ss", f"{ini:.3f}"]
            cmd += ["-i", str(video), "-t", f"{trecho:.3f}"]
            filtros = ([f"fps={fps}"] if fps else []) + escala
            if filtros:
                cmd += ["-vf", ",".join(filtros)]
            if not fps:
                cmd += ["-fps_mode", "passthrough"]
            cmd += qual + [str(out / f"{nome}_%06d.{fmt}")]

            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            with LOCK:
                c["proc"] = p
            for linha in p.stdout:
                m = re.match(r"frame=(\d+)", linha.strip())
                if m:
                    k = int(m.group(1))
                    upd(jid, feitos=k, pct=round(min(k / total, 1) * 100, 1))
            p.wait()
            with LOCK:
                c["proc"] = None
            if c["cancelar"].is_set():
                raise Cancelado()
            if p.returncode != 0:
                raise RuntimeError("O ffmpeg não conseguiu ler esse vídeo: " + (p.stderr.read() or "")[-300:])

        try:
            video.unlink()
        except Exception:
            pass

        imgs = sorted(out.iterdir())
        if not imgs:
            raise RuntimeError("Nenhum frame foi gerado nesse trecho.")

        # 4) ZIP
        n = len(imgs)
        upd(jid, fase="compactando", total=n, feitos=0, pct=0, msg="Montando o ZIP…", inicio_fase=time.time())
        zip_path = pasta / "frames.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as z:
            for i, img in enumerate(imgs, 1):
                if i % 25 == 0:
                    esperar_se_pausado(jid)
                z.write(img, img.name)
                img.unlink()
                if i % 25 == 0 or i == n:
                    upd(jid, feitos=i, pct=round(i / n * 100, 1))
        shutil.rmtree(out, ignore_errors=True)
        upd(jid, fase="pronto", pct=100, total=n, feitos=n,
            tamanho=zip_path.stat().st_size, msg=f"Pronto! {n} frames no ZIP.")
    except Cancelado:
        upd(jid, fase="cancelado", msg="Cancelado. Nada foi guardado.")
        shutil.rmtree(pasta, ignore_errors=True)
    except Exception as e:
        upd(jid, fase="erro", msg=str(e))
        shutil.rmtree(pasta, ignore_errors=True)


@app.post("/extrair")
def extrair():
    arquivo = request.files.get("arquivo")
    url = (request.form.get("url") or "").strip()
    tem_arq = bool(arquivo and arquivo.filename)
    if not tem_arq and not url.startswith(("http://", "https://")):
        return "Envie um vídeo ou cole um link válido.", 400

    try:
        ini, fim = tempo(request.form.get("ini")), tempo(request.form.get("fim"))
    except ValueError as e:
        return str(e), 400
    if ini is not None and fim is not None and fim <= ini:
        return "O fim do trecho precisa ser depois do início.", 400

    modo = request.form.get("modo", "todos")
    if modo not in ("todos", "fps", "resumo"):
        modo = "todos"
    fps, qtd = num(request.form.get("fps")), num(request.form.get("qtd"))
    if modo == "fps" and not (fps and 0 < fps <= 240):
        return "Escolha quantos frames por segundo (entre 0,1 e 240).", 400
    if modo == "resumo" and not (qtd and 1 <= qtd <= MAX_RESUMO):
        return f"Escolha a quantidade de frames do resumo (entre 1 e {MAX_RESUMO}).", 400

    with LOCK:
        ativos = sum(1 for j in JOBS.values() if j["fase"] in ATIVAS)
    if ativos >= 2:
        return "O servidor já está processando outros vídeos. Tente de novo em alguns minutos.", 429

    jid = uuid.uuid4().hex[:12]
    pasta = BASE / jid
    pasta.mkdir()
    opts = {"modo": modo, "fps": fps, "qtd": qtd, "ini": ini, "fim": fim,
            "larg": num(request.form.get("larg")),
            "fmt": "png" if request.form.get("fmt") == "png" else "jpg",
            "q": request.form.get("q", "best"), "titulo": "video"}
    video = None
    if tem_arq:
        ext = Path(arquivo.filename).suffix.lower()[:6] or ".mp4"
        video = pasta / f"video{ext}"
        arquivo.save(video)
        opts["titulo"] = Path(arquivo.filename).stem
        url = ""

    rodando = threading.Event()
    rodando.set()
    with LOCK:
        JOBS[jid] = {"fase": "na fila", "msg": "Começando…", "pct": 0, "total": 0, "feitos": 0,
                     "criado": time.time(), "nome": "frames"}
        CTRL[jid] = {"rodando": rodando, "cancelar": threading.Event(), "proc": None}
    threading.Thread(target=processar, args=(jid, video, url, opts), daemon=True).start()
    return jsonify(id=jid)


@app.post("/controle/<jid>/<acao>")
def controle(jid, acao):
    with LOCK:
        j, c = JOBS.get(jid), CTRL.get(jid)
        if not j or not c:
            return jsonify(ok=False, msg="Esse trabalho não existe mais."), 404
        if j["fase"] not in ATIVAS:
            return jsonify(ok=False, msg="Esse trabalho já terminou."), 409
        p = c.get("proc")
        if acao == "pausar" and j["fase"] != "pausado":
            c["rodando"].clear()
            if p and p.poll() is None:
                p.send_signal(signal.SIGSTOP)
            j["fase_antes"] = j["fase"]
            j["fase"] = "pausado"
            j["pausado_em"] = time.time()
        elif acao == "continuar" and j["fase"] == "pausado":
            if p and p.poll() is None:
                p.send_signal(signal.SIGCONT)
                j["inicio_fase"] = j.get("inicio_fase", time.time()) + (time.time() - j.get("pausado_em", time.time()))
            j["fase"] = j.pop("fase_antes", "separando")
            c["rodando"].set()
        elif acao == "cancelar":
            c["cancelar"].set()
            c["rodando"].set()
            if p and p.poll() is None:
                p.send_signal(signal.SIGCONT)
                p.terminate()
            j["fase"] = "cancelando"
            j["msg"] = "Cancelando…"
        else:
            return jsonify(ok=False, msg="Ação inválida."), 400
    return jsonify(ok=True)


@app.get("/status/<jid>")
def status(jid):
    with LOCK:
        j = dict(JOBS.get(jid) or {})
    if not j:
        return jsonify(fase="sumiu", msg="Esse trabalho não existe mais no servidor (ele foi reiniciado ou o prazo de 2 horas passou)."), 404
    resto = None
    if j.get("fase") in ("separando", "compactando") and j.get("feitos"):
        dec = time.time() - j.get("inicio_fase", time.time())
        resto = round(dec / j["feitos"] * max(j["total"] - j["feitos"], 0))
    return jsonify(fase=j["fase"], msg=j["msg"], pct=j["pct"], total=j["total"], feitos=j["feitos"],
                   resto=resto, tamanho=j.get("tamanho"), nome=j.get("nome"), antes=j.get("fase_antes"))


@app.get("/baixar/<jid>")
def baixar(jid):
    with LOCK:
        j = JOBS.get(jid)
    z = BASE / jid / "frames.zip"
    if not j or j["fase"] != "pronto" or not z.exists():
        return "Esse ZIP não está disponível.", 404
    return send_file(z, mimetype="application/zip", as_attachment=True,
                     download_name=f"{j.get('nome') or 'frames'}_frames.zip")


@app.get("/")
def home():
    return PAGE


PAGE = r"""<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Extrator de frames</title>
<style>
body{margin:0;background:#111;color:#f2efe8;font:16px/1.5 system-ui,sans-serif}
main{max-width:720px;margin:0 auto;padding:40px 18px}
h1{font-size:40px;line-height:1.05;margin:0 0 8px}h1 span{color:#ffc21a}
h3{margin:26px 0 0;font-size:17px}
p{color:#bdb8ae}label{display:block;margin-top:14px;font-weight:600;font-size:14px;color:#bdb8ae}
input,select{width:100%;min-height:46px;font-size:16px;border-radius:10px;border:1px solid #333;background:#1c1c1c;color:#fff;padding:0 12px;box-sizing:border-box}
input[type=file]{padding:10px 12px}
input:focus-visible,select:focus-visible,button:focus-visible,a:focus-visible{outline:3px solid #ffc21a;outline-offset:2px}
.row2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
.tabs{display:grid;grid-template-columns:1fr 1fr;gap:6px;background:#1c1c1c;border-radius:12px;padding:5px;margin-top:22px}
.tabs.t3{grid-template-columns:repeat(3,minmax(0,1fr));margin-top:10px}
.tabs button{margin:0;min-height:44px;background:transparent;color:#bdb8ae;font-size:15px;padding:4px}
.tabs button.on{background:#ffc21a;color:#111}
button,.btn{font:inherit;font-weight:700;border:0;border-radius:10px;cursor:pointer}
.go,.btn{display:block;text-align:center;text-decoration:none;margin-top:20px;min-height:48px;line-height:48px;width:100%;font-size:17px;background:#ffc21a;color:#111}
button:disabled{opacity:.5}
.hide{display:none!important}small{color:#8d887f;display:block;margin-top:4px}
video{width:100%;max-height:300px;background:#000;border-radius:10px;margin-top:12px}
.marca{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:8px}
.marca button{min-height:44px;background:#262626;color:#f2efe8;font-size:15px}
.resumo{margin-top:16px;padding:12px 14px;background:#1a1a1a;border-left:4px solid #ffc21a;border-radius:8px;color:#e6e2da}
#job{margin-top:26px;background:#1a1a1a;border:1px solid #2c2c2c;border-radius:14px;padding:18px}
#job h2{margin:0;font-size:20px}
.etapas{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;margin-top:14px;font-size:13px;color:#77736b}
.etapas div{border-top:4px solid #333;padding-top:6px}
.etapas .on{border-color:#ffc21a;color:#f2efe8}.etapas .ok{border-color:#6c6;color:#bdb8ae}
.bar{height:14px;background:#2a2a2a;border-radius:8px;overflow:hidden;margin-top:16px}.bar i{display:block;height:100%;width:0;background:#ffc21a;transition:width .4s}
.bar.pausa i{background:#8d887f}
.num{display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;margin-top:8px;font-variant-numeric:tabular-nums}
.num b{font-size:22px}
.ctl{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:14px}
.ctl button{min-height:46px;background:#262626;color:#f2efe8}
.ctl .cancel{background:#3a1d19;color:#ffb3a6}
#aviso{margin-top:12px;font-size:14px;color:#bdb8ae}
.err{color:#ff9b8a}
.lnk{background:none;color:#bdb8ae;text-decoration:underline;margin-top:10px;padding:8px 0}
dialog{background:#1c1c1c;color:#f2efe8;border:1px solid #333;border-radius:14px;max-width:340px}
dialog::backdrop{background:#000a}
dialog div{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:14px}
dialog button{min-height:44px;background:#262626;color:#f2efe8}dialog .cancel{background:#7a2416;color:#fff}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
</style></head><body><main>
<h1>Vídeo em <span>frames</span></h1>
<p>Envie um vídeo do seu aparelho ou cole um link. Escolha o trecho e quantos frames quer, e receba tudo num ZIP.</p>
<div id="form">
<div class="tabs"><button type="button" id="tArq" class="on">Enviar arquivo</button><button type="button" id="tLink">Colar link</button></div>
<form id="f">
<div id="pArq"><label>Vídeo do seu aparelho<input id="arq" name="arquivo" type="file" accept="video/*"></label><small>Até 300 MB. Funciona com vídeos baixados do YouTube, da galeria, etc.</small>
 <video id="prev" class="hide" controls playsinline muted preload="metadata"></video>
 <div class="marca hide" id="marca"><button type="button" id="mIni">Marcar início aqui</button><button type="button" id="mFim">Marcar fim aqui</button></div>
</div>
<div id="pLink" class="hide"><label>Link<input id="url" name="url" type="url" placeholder="https://..."></label><small>Vimeo, X, Instagram, sites de notícia, link direto .mp4 e outros. O YouTube costuma bloquear servidores: para vídeos de lá, baixe o vídeo e use "Enviar arquivo".</small>
 <label>Qualidade do vídeo<select name="q"><option value="best">Melhor</option><option value="720">Até 720p</option><option value="480">Até 480p</option></select></label></div>

<h3>Trecho do vídeo</h3>
<div class="row2">
<label>Início (min:seg)<input id="ini" name="ini" inputmode="decimal" placeholder="0:00"></label>
<label>Fim (min:seg)<input id="fim" name="fim" inputmode="decimal" placeholder="até o final"></label>
</div>
<small>Ex.: início 2:30 e fim 5:00. Deixe vazio para usar o vídeo inteiro. Também aceita horas: 1:05:30.</small>

<h3>Quais frames</h3>
<input type="hidden" name="modo" id="modo" value="todos">
<div class="tabs t3" id="modos"><button type="button" data-m="todos" class="on">Todos</button><button type="button" data-m="fps">Por segundo</button><button type="button" data-m="resumo">Resumo</button></div>
<div id="cFps" class="hide"><label>Frames por segundo<input id="fps" name="fps" type="number" step="any" min="0.1" max="240" value="1"></label><small>Ex.: 1 = um frame a cada segundo; 0.5 = um a cada 2 segundos.</small></div>
<div id="cRes" class="hide"><label>Quantos frames no resumo<input id="qtd" name="qtd" type="number" min="1" max="5000" step="1" value="100"></label><small>O trecho é dividido em partes iguais e sai um frame de cada parte.</small></div>
<p class="resumo" id="calc">Escolha um vídeo para ver quantos frames vão sair.</p>

<h3>Imagem</h3>
<div class="row2">
<label>Formato<select name="fmt"><option value="jpg">JPG (menor)</option><option value="png">PNG (sem perda)</option></select></label>
<label>Largura máx. (px)<input name="larg" type="number" min="32" placeholder="original"></label>
</div>
<button class="go" id="b">Gerar frames</button>
<p id="st" class="err"></p>
</form>
</div>

<section id="job" class="hide">
 <h2 id="jt">Processando</h2>
 <div class="etapas" id="et"><div>1. Envio</div><div>2. Download</div><div>3. Frames</div><div>4. ZIP</div></div>
 <div class="bar" id="barra"><i id="bi"></i></div>
 <div class="num"><span><b id="pc">0%</b></span><span id="cont"></span><span id="eta"></span></div>
 <p id="jm"></p>
 <div class="ctl hide" id="ctl"><button type="button" id="bPausa">Pausar</button><button type="button" class="cancel" id="bCancel">Cancelar</button></div>
 <p id="aviso"></p>
 <a class="btn hide" id="dl" href="#">Baixar ZIP</a>
 <button class="lnk" id="novo" type="button">Processar outro vídeo</button>
</section>

<dialog id="dlg"><b>Cancelar o processamento?</b><p>Os frames já separados serão apagados.</p><div><button type="button" id="dNao">Voltar</button><button type="button" class="cancel" id="dSim">Cancelar</button></div></dialog>

<script>
{
const $=i=>document.getElementById(i),f=$('f'),st=$('st'),b=$('b');
let modo='arq',timer=null,falhas=0,jobId=null,fase='',dur=0;
const ATIVO=['na fila','baixando','separando','compactando','pausado'];
const fmtN=n=>Number(n||0).toLocaleString('pt-BR');
const fmtT=s=>s==null?'':s<60?s+' s':s<3600?Math.floor(s/60)+' min '+(s%60)+' s':Math.floor(s/3600)+' h '+Math.floor(s%3600/60)+' min';
const mmss=s=>{s=Math.max(0,s);const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=Math.round((s%60)*10)/10;const xs=(x<10?'0':'')+(Number.isInteger(x)?x:x.toFixed(1));return h?h+':'+String(m).padStart(2,'0')+':'+xs:m+':'+xs};
const lerT=v=>{v=(v||'').trim().replace(',','.');if(!v)return null;const p=v.split(':').map(Number);if(p.some(isNaN))return NaN;return p.reduce((a,c)=>a*60+c,0)};
const mem={get(){try{return localStorage.getItem('extrator_job')}catch(e){return null}},set(v){try{v?localStorage.setItem('extrator_job',v):localStorage.removeItem('extrator_job')}catch(e){}}};

function setOrig(m){modo=m;$('tArq').classList.toggle('on',m==='arq');$('tLink').classList.toggle('on',m==='link');
 $('pArq').classList.toggle('hide',m!=='arq');$('pLink').classList.toggle('hide',m!=='link');calc()}
$('tArq').onclick=()=>setOrig('arq');$('tLink').onclick=()=>setOrig('link');

[...$('modos').children].forEach(bt=>bt.onclick=()=>{const m=bt.dataset.m;$('modo').value=m;
 [...$('modos').children].forEach(x=>x.classList.toggle('on',x===bt));
 $('cFps').classList.toggle('hide',m!=='fps');$('cRes').classList.toggle('hide',m!=='resumo');calc()});

$('arq').onchange=()=>{const fl=$('arq').files[0];dur=0;
 if(!fl){$('prev').classList.add('hide');$('marca').classList.add('hide');calc();return}
 const v=$('prev');v.src=URL.createObjectURL(fl);v.classList.remove('hide');$('marca').classList.remove('hide');calc()};
$('prev').onloadedmetadata=()=>{dur=$('prev').duration||0;calc()};
$('prev').onerror=()=>{$('prev').classList.add('hide');$('marca').classList.add('hide');dur=0;calc()};
$('mIni').onclick=()=>{$('ini').value=mmss($('prev').currentTime);calc()};
$('mFim').onclick=()=>{$('fim').value=mmss($('prev').currentTime);calc()};
['ini','fim','fps','qtd'].forEach(i=>$(i).addEventListener('input',calc));

function calc(){
 const el=$('calc'),m=$('modo').value,a=lerT($('ini').value),z=lerT($('fim').value);
 if(Number.isNaN(a)||Number.isNaN(z)){el.textContent='Não entendi o tempo. Use minutos:segundos, como 2:30.';return}
 const ini=a||0;let fim=z;
 if(dur&&(fim==null||fim>dur))fim=dur;
 if(dur&&ini>=dur){el.textContent='O início passa do fim do vídeo ('+mmss(Math.round(dur))+').';return}
 if(fim!=null&&fim<=ini){el.textContent='O fim precisa ser depois do início.';return}
 const tr=fim!=null?fim-ini:null;
 const trTxt=tr!=null?('Trecho: '+mmss(ini)+' até '+mmss(fim)+' ('+fmtT(Math.round(tr))+')'+(dur?' de um vídeo de '+mmss(Math.round(dur)):'')):(ini?'Do '+mmss(ini)+' até o final':'Vídeo inteiro');
 let fr='';
 if(m==='resumo'){const q=+$('qtd').value||0;fr=fmtN(q)+' frames igualmente espaçados'+(tr&&q?' (1 a cada '+(tr/q).toFixed(2).replace('.',',')+' s)':'')}
 else if(m==='fps'){const v=+$('fps').value||0;fr=tr&&v?'cerca de '+fmtN(Math.floor(tr*v))+' frames':v+' frame(s) por segundo'}
 else fr=tr?'cerca de '+fmtN(Math.round(tr*30))+' frames se o vídeo for 30 fps (o número exato aparece no processamento)':'todos os frames do vídeo';
 el.textContent=trTxt+' → '+fr+'.'}
calc();

function etapa(i){[...$('et').children].forEach((d,k)=>{d.className=k<i?'ok':k===i?'on':''})}
function mostrarJob(){$('form').classList.add('hide');$('job').classList.remove('hide');$('dl').classList.add('hide');$('jm').className=''}
function barra(p){$('bi').style.width=p+'%';$('pc').textContent=Math.floor(p)+'%'}

f.onsubmit=e=>{e.preventDefault();st.textContent='';
 const fd=new FormData(f),m=$('modo').value;
 if(modo==='arq'){if(!$('arq').files.length){st.textContent='Escolha um vídeo primeiro.';return}
  if($('arq').files[0].size>300*1024*1024){st.textContent='O arquivo passa de 300 MB. Corte o vídeo ou use um trecho menor.';return}
  fd.delete('url');fd.delete('q')}
 else{if(!/^https?:/i.test($('url').value.trim())){st.textContent='Cole um link que comece com https://';return}fd.delete('arquivo')}
 const a=lerT($('ini').value),z=lerT($('fim').value);
 if(Number.isNaN(a)||Number.isNaN(z)){st.textContent='Não entendi o tempo. Use minutos:segundos, como 2:30.';return}
 if(a!=null&&z!=null&&z<=a){st.textContent='O fim do trecho precisa ser depois do início.';return}
 if(m!=='fps')fd.delete('fps');if(m!=='resumo')fd.delete('qtd');
 b.disabled=true;mostrarJob();$('ctl').classList.add('hide');etapa(modo==='arq'?0:1);barra(0);$('cont').textContent='';$('eta').textContent='';
 $('jt').textContent=modo==='arq'?'Enviando o vídeo':'Começando';
 $('jm').textContent=modo==='arq'?'Enviando o arquivo para o servidor…':'Conectando ao servidor…';
 $('aviso').textContent=modo==='arq'?'Durante o envio, mantenha esta aba aberta e a tela ligada. Depois que o envio terminar, pode trocar de aba: o servidor continua sozinho.':'';
 const x=new XMLHttpRequest();x.open('POST','/extrair');const t0=Date.now();
 x.upload.onprogress=ev=>{if(ev.lengthComputable&&modo==='arq'){const p=ev.loaded/ev.total*100;barra(p);
  $('cont').textContent=(ev.loaded/1048576).toFixed(1)+' de '+(ev.total/1048576).toFixed(1)+' MB';
  const v=ev.loaded/((Date.now()-t0)/1000);if(v>0)$('eta').textContent='faltam ~'+fmtT(Math.round((ev.total-ev.loaded)/v))}};
 x.onload=()=>{b.disabled=false;
  if(x.status!==200){voltar(x.responseText||'Erro no servidor.');return}
  const id=JSON.parse(x.responseText).id;mem.set(id);acompanhar(id)};
 x.onerror=()=>{b.disabled=false;voltar('A conexão caiu durante o envio. Confira a internet e tente de novo (se o servidor estava parado, ele leva ~1 minuto para ligar).')};
 x.send(fd)};

function voltar(m){clearTimeout(timer);mem.set(null);jobId=null;$('job').classList.add('hide');$('form').classList.remove('hide');st.textContent=m;document.title='Extrator de frames'}

async function controle(acao){if(!jobId)return;$('bPausa').disabled=$('bCancel').disabled=true;
 try{const r=await fetch('/controle/'+jobId+'/'+acao,{method:'POST'});const j=await r.json();if(!j.ok)$('aviso').textContent=j.msg||'Não deu certo.'}
 catch(e){$('aviso').textContent='Sem conexão com o servidor. Tente de novo.'}
 $('bPausa').disabled=$('bCancel').disabled=false;acompanhar(jobId)}
$('bPausa').onclick=()=>controle(fase==='pausado'?'continuar':'pausar');
$('bCancel').onclick=()=>{try{$('dlg').showModal()}catch(e){controle('cancelar')}};
$('dNao').onclick=()=>$('dlg').close();$('dSim').onclick=()=>{$('dlg').close();controle('cancelar')};

const nomes={'na fila':'Na fila',baixando:'Baixando o vídeo',separando:'Separando os frames',compactando:'Montando o ZIP',pausado:'Pausado',cancelando:'Cancelando…',cancelado:'Cancelado',pronto:'Pronto!',erro:'Deu erro'};
function acompanhar(id){clearTimeout(timer);jobId=id;mostrarJob();
 $('aviso').textContent='Pode trocar de aba ou bloquear a tela: o servidor continua trabalhando, e ao voltar aqui o progresso aparece de novo. Só não feche esta página por mais de 15 minutos, porque o servidor gratuito desliga quando ninguém o acessa.';
 const tick=async()=>{
  try{const r=await fetch('/status/'+id,{cache:'no-store'});const j=await r.json();falhas=0;fase=j.fase;
   if(j.fase==='sumiu'){voltar(j.msg);return}
   const ef=j.fase==='pausado'?j.antes:j.fase;
   const idx={'na fila':1,baixando:1,separando:2,compactando:3,pronto:4}[ef];
   if(idx!=null)etapa(idx);barra(j.pct||0);
   $('barra').classList.toggle('pausa',j.fase==='pausado');
   $('jt').textContent=nomes[j.fase]||'';
   $('jm').textContent=j.fase==='pausado'?'Pausado. Toque em Continuar para seguir de onde parou.':(j.msg||'');
   $('cont').textContent=j.total&&ef!=='baixando'?fmtN(j.feitos)+' de '+fmtN(j.total)+(ef==='compactando'?' no ZIP':' frames'):'';
   $('eta').textContent=j.resto!=null&&j.fase!=='pausado'?'faltam ~'+fmtT(j.resto):'';
   $('ctl').classList.toggle('hide',!ATIVO.includes(j.fase));
   $('bPausa').textContent=j.fase==='pausado'?'Continuar':'Pausar';
   $('bPausa').classList.toggle('hide',j.fase==='baixando'||j.fase==='na fila');
   document.title=j.fase==='pronto'?'✓ Pronto — Extrator':j.fase==='pausado'?'⏸ Pausado — Extrator':'('+Math.floor(j.pct||0)+'%) Extrator de frames';
   if(j.fase==='pronto'){const a=$('dl');a.href='/baixar/'+id;a.textContent='Baixar ZIP ('+(j.tamanho/1048576).toFixed(1)+' MB)';a.classList.remove('hide');$('aviso').textContent='O ZIP fica disponível por 2 horas.';return}
   if(j.fase==='erro'||j.fase==='cancelado'){if(j.fase==='erro')$('jm').className='err';$('aviso').textContent='';mem.set(null);document.title='Extrator de frames';return}
  }catch(e){falhas++;$('aviso').textContent='Sem conexão com o servidor agora… tentando de novo ('+falhas+'). O trabalho continua lá.'}
  timer=setTimeout(tick,falhas?4000:1500)};
 tick()}

$('novo').onclick=()=>{if(jobId&&ATIVO.includes(fase)){try{$('dlg').showModal();return}catch(e){}}
 mem.set(null);clearTimeout(timer);jobId=null;$('job').classList.add('hide');$('form').classList.remove('hide');document.title='Extrator de frames'};
document.addEventListener('visibilitychange',()=>{const id=mem.get();if(!document.hidden&&id&&!$('job').classList.contains('hide'))acompanhar(id)});

const salvo=mem.get();if(salvo)acompanhar(salvo);
}
</script></main></body></html>"""


if __name__ == "__main__":
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    print("Abra http://localhost:5000 no navegador")
    app.run(host=host, port=int(os.environ.get("PORT", 5000)), threaded=True)
