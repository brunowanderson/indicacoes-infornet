"""Controle de indicações dos técnicos — InforNet.

Flask + SQLite. Rodar com: gunicorn -w 1 --threads 4 -b 0.0.0.0:8080 app:app
(use 1 worker: a sincronização automática roda numa thread dentro do processo)
"""
import json
import os
import secrets
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from sgp import SGP, SGPError, fmt_cpf, so_digitos

BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE, "data"))
DB_PATH = os.path.join(DATA_DIR, "indicacoes.db")
os.makedirs(DATA_DIR, exist_ok=True)

app = Flask(__name__)


def _secret_key():
    k = os.environ.get("SECRET_KEY")
    if k:
        return k
    p = os.path.join(DATA_DIR, ".secret_key")
    if not os.path.exists(p):
        with open(p, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(p, 0o600)
    return open(p).read().strip()


app.secret_key = _secret_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  PERMANENT_SESSION_LIFETIME=timedelta(days=7))

STATUS = {
    "indicado": "Aguardando instalação",
    "ativo": "Aguardando 1ª mensalidade",
    "liberada": "Comissão liberada",
    "paga": "Comissão paga",
}
PERFIS = {"admin": "Administrador", "sec": "Secretária"}
MESES = ["Jan", "Fev", "Mar", "Abr", "Mai", "Jun", "Jul", "Ago", "Set", "Out", "Nov", "Dez"]
MESES_LONGOS = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto",
                "setembro", "outubro", "novembro", "dezembro"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS config (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS usuarios (
  id INTEGER PRIMARY KEY, nome TEXT, login TEXT UNIQUE NOT NULL, senha_hash TEXT NOT NULL,
  perfil TEXT NOT NULL DEFAULT 'admin', ativo INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS tecnicos (
  id INTEGER PRIMARY KEY, nome TEXT NOT NULL, telefone TEXT, pix TEXT,
  codigo TEXT UNIQUE NOT NULL, ativo INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS indicacoes (
  id INTEGER PRIMARY KEY, tecnico_id INTEGER NOT NULL REFERENCES tecnicos(id),
  cliente TEXT, cpf TEXT UNIQUE NOT NULL, telefone TEXT, endereco TEXT,
  criado_em TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'indicado',
  retorno INTEGER DEFAULT 0, contratos_antigos TEXT DEFAULT '',
  contrato_id TEXT, valor_fatura REAL, comissao REAL,
  liberada_em TEXT, paga_em TEXT, mes_pago TEXT, cancelou INTEGER DEFAULT 0,
  obs TEXT, origem TEXT DEFAULT 'admin', ultimo_sync TEXT, erro_sync TEXT,
  manual INTEGER DEFAULT 0, ref_data TEXT);
CREATE TABLE IF NOT EXISTS log_sync (id INTEGER PRIMARY KEY, quando TEXT, ok INTEGER, resumo TEXT);
"""

DEFAULTS = {
    "sgp_url": "", "sgp_app": "", "sgp_token": "",
    "sgp_ep_cliente": "/api/ura/consultacliente/", "sgp_ep_titulos": "/api/ura/titulos/",
    "sgp_formato": "json", "sgp_timeout": "30", "sync_minutos": "1440",
    "pct": "0.5", "ex_conta": "1",
}


# ---------------- banco ----------------
def conectar():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c


def db():
    if "db" not in g:
        g.db = conectar()
    return g.db


@app.teardown_appcontext
def _fechar(_):
    d = g.pop("db", None)
    if d:
        d.close()


def init_db():
    c = conectar()
    c.executescript(SCHEMA)
    ucols = {r[1] for r in c.execute("PRAGMA table_info(usuarios)")}
    for col, tipo in (("perfil", "TEXT NOT NULL DEFAULT 'admin'"), ("ativo", "INTEGER NOT NULL DEFAULT 1")):
        if col not in ucols:
            c.execute(f"ALTER TABLE usuarios ADD COLUMN {col} {tipo}")
    cols = {r[1] for r in c.execute("PRAGMA table_info(indicacoes)")}
    for col, tipo in (("manual", "INTEGER DEFAULT 0"), ("ref_data", "TEXT")):
        if col not in cols:
            c.execute(f"ALTER TABLE indicacoes ADD COLUMN {col} {tipo}")
    for k, v in DEFAULTS.items():
        c.execute("INSERT OR IGNORE INTO config(k, v) VALUES (?, ?)", (k, v))
    c.commit()
    c.close()
    try:
        os.chmod(DB_PATH, 0o600)
    except OSError:
        pass


def cfg(c=None):
    c = c or db()
    return {r["k"]: r["v"] for r in c.execute("SELECT k, v FROM config")}


def set_cfg(c, **kv):
    for k, v in kv.items():
        c.execute("INSERT INTO config(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))
    c.commit()


def sgp_cliente(conf):
    return SGP(conf.get("sgp_url"), conf.get("sgp_app"), conf.get("sgp_token"),
               conf.get("sgp_ep_cliente") or DEFAULTS["sgp_ep_cliente"],
               conf.get("sgp_ep_titulos") or DEFAULTS["sgp_ep_titulos"],
               conf.get("sgp_formato") or "json", int(conf.get("sgp_timeout") or 30))


def hoje():
    return date.today()


def mes_ref(d=None):
    d = d or hoje()
    return f"{MESES[d.month - 1]}/{d.year}"


# ---------------- filtros de template ----------------
@app.template_filter("brl")
def brl(v):
    if v is None:
        return "—"
    s = f"{v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R$ {s}"


@app.template_filter("dmy")
def dmy(s):
    if not s:
        return ""
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return s


@app.template_filter("dthr")
def dthr(s):
    if not s:
        return ""
    try:
        return datetime.fromisoformat(s).strftime("%d/%m/%Y às %H:%M")
    except ValueError:
        return s


@app.template_filter("cpf")
def _cpf(s):
    return fmt_cpf(s)


@app.context_processor
def _ctx():
    return {"STATUS": STATUS, "csrf": csrf_token, "usuario": session.get("nome"), "PERFIS": PERFIS,
            "is_admin": g.get("perfil") == "admin"}


# ---------------- segurança ----------------
def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


@app.before_request
def _proteger():
    if request.method == "POST":
        tok = request.form.get("csrf") or request.headers.get("X-CSRF")
        if not tok or tok != session.get("csrf"):
            abort(400, "Sessão expirada. Recarregue a página e tente de novo.")


def login_req(f):
    @wraps(f)
    def w(*a, **k):
        if not session.get("uid"):
            if not db().execute("SELECT 1 FROM usuarios").fetchone():
                return redirect(url_for("setup"))
            return redirect(url_for("login", next=request.path))
        u = db().execute("SELECT perfil, ativo FROM usuarios WHERE id=?", (session["uid"],)).fetchone()
        if not u or not u["ativo"]:
            session.clear()
            flash("Seu acesso foi desativado. Fale com o administrador.", "erro")
            return redirect(url_for("login"))
        g.perfil = u["perfil"]
        return f(*a, **k)
    return w


def admin_req(f):
    @wraps(f)
    @login_req
    def w(*a, **k):
        if g.perfil != "admin":
            if request.method == "POST" and request.path.startswith("/config/testar"):
                return jsonify({"ok": False, "msg": "Somente administradores."}), 403
            flash("Essa área é só para administradores.", "erro")
            return redirect(url_for("painel"))
        return f(*a, **k)
    return w


_tentativas = {}


def _limitar(chave, max_=8, janela=300):
    agora = time.time()
    lst = [t for t in _tentativas.get(chave, []) if agora - t < janela]
    lst.append(agora)
    _tentativas[chave] = lst
    return len(lst) > max_


# ---------------- autenticação ----------------
@app.route("/setup", methods=["GET", "POST"])
def setup():
    if db().execute("SELECT 1 FROM usuarios").fetchone():
        return redirect(url_for("login"))
    if request.method == "POST":
        nome, login_, s1, s2 = (request.form.get(x, "").strip() for x in ("nome", "login", "senha", "senha2"))
        if not (nome and login_ and s1):
            flash("Preencha todos os campos.", "erro")
        elif len(s1) < 8:
            flash("A senha precisa ter pelo menos 8 caracteres.", "erro")
        elif s1 != s2:
            flash("As senhas não conferem.", "erro")
        else:
            db().execute("INSERT INTO usuarios(nome, login, senha_hash, perfil) VALUES (?,?,?, 'admin')",
                         (nome, login_.lower(), generate_password_hash(s1)))
            db().commit()
            flash("Administrador criado. Entre com seu usuário e senha.", "ok")
            return redirect(url_for("login"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if _limitar("login:" + (request.remote_addr or "")):
            flash("Muitas tentativas. Aguarde alguns minutos.", "erro")
            return render_template("login.html"), 429
        u = db().execute("SELECT * FROM usuarios WHERE login=?",
                         (request.form.get("login", "").strip().lower(),)).fetchone()
        if u and u["ativo"] and check_password_hash(u["senha_hash"], request.form.get("senha", "")):
            session.clear()
            session.permanent = True
            session.update(uid=u["id"], nome=u["nome"])
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("painel"))
        flash("Usuário ou senha incorretos.", "erro")
    return render_template("login.html")


@app.route("/sair")
def sair():
    session.clear()
    return redirect(url_for("login"))


@app.route("/conta", methods=["GET", "POST"])
@login_req
def conta():
    if request.method == "POST":
        u = db().execute("SELECT * FROM usuarios WHERE id=?", (session["uid"],)).fetchone()
        s1 = request.form.get("nova", "")
        if not check_password_hash(u["senha_hash"], request.form.get("atual", "")):
            flash("Senha atual incorreta.", "erro")
        elif len(s1) < 8 or s1 != request.form.get("nova2"):
            flash("A nova senha precisa ter 8+ caracteres e conferir nos dois campos.", "erro")
        else:
            db().execute("UPDATE usuarios SET senha_hash=? WHERE id=?", (generate_password_hash(s1), u["id"]))
            db().commit()
            flash("Senha alterada.", "ok")
        return redirect(url_for("conta"))
    return render_template("conta.html")


def _admins_ativos(excluir=None):
    return db().execute("SELECT COUNT(*) FROM usuarios WHERE perfil='admin' AND ativo=1 AND id!=?",
                        (excluir or 0,)).fetchone()[0]


@app.route("/usuarios", methods=["GET", "POST"])
@admin_req
def usuarios():
    c = db()
    if request.method == "POST":
        f = request.form
        acao = f.get("acao")
        alvo = c.execute("SELECT * FROM usuarios WHERE id=?", (f.get("id") or 0,)).fetchone()
        if acao == "novo":
            nome, login_, s1 = (f.get(x, "").strip() for x in ("nome", "login", "senha"))
            perfil = f.get("perfil") if f.get("perfil") in PERFIS else "sec"
            if not (nome and login_ and len(s1) >= 8):
                flash("Informe nome, usuário e uma senha com 8 ou mais caracteres.", "erro")
            else:
                try:
                    c.execute("INSERT INTO usuarios(nome, login, senha_hash, perfil) VALUES (?,?,?,?)",
                              (nome, login_.lower(), generate_password_hash(s1), perfil))
                    flash(f"Usuário {login_.lower()} criado como {PERFIS[perfil]}.", "ok")
                except sqlite3.IntegrityError:
                    flash("Esse usuário já existe.", "erro")
        elif not alvo:
            flash("Usuário não encontrado.", "erro")
        elif acao == "perfil":
            perfil = f.get("perfil")
            if perfil not in PERFIS:
                flash("Perfil inválido.", "erro")
            elif perfil != "admin" and alvo["perfil"] == "admin" and alvo["ativo"] and not _admins_ativos(alvo["id"]):
                flash("Precisa existir pelo menos um administrador ativo.", "erro")
            else:
                c.execute("UPDATE usuarios SET perfil=? WHERE id=?", (perfil, alvo["id"]))
                flash(f"{alvo['nome']} agora é {PERFIS[perfil]}.", "ok")
        elif acao == "ativo":
            if alvo["ativo"] and alvo["perfil"] == "admin" and not _admins_ativos(alvo["id"]):
                flash("Precisa existir pelo menos um administrador ativo.", "erro")
            else:
                c.execute("UPDATE usuarios SET ativo=1-ativo WHERE id=?", (alvo["id"],))
                flash(f"{alvo['nome']} {'desativado' if alvo['ativo'] else 'reativado'}.", "ok")
        elif acao == "senha":
            s1 = f.get("senha", "")
            if len(s1) < 8:
                flash("A nova senha precisa ter 8 ou mais caracteres.", "erro")
            else:
                c.execute("UPDATE usuarios SET senha_hash=? WHERE id=?", (generate_password_hash(s1), alvo["id"]))
                flash(f"Senha de {alvo['nome']} redefinida.", "ok")
        c.commit()
        return redirect(url_for("usuarios"))
    us = c.execute("SELECT id, nome, login, perfil, ativo FROM usuarios ORDER BY ativo DESC, nome").fetchall()
    return render_template("usuarios.html", usuarios=us, admins=_admins_ativos())


# ---------------- painel ----------------
@app.route("/")
@login_req
def painel():
    c = db()
    d = hoje()
    ini_mes = d.replace(day=1).isoformat()
    ini_ano = d.replace(month=1, day=1).isoformat()
    tot = c.execute("SELECT COUNT(*) FROM indicacoes").fetchone()[0]
    conv = c.execute("SELECT COUNT(*) FROM indicacoes WHERE status!='indicado'").fetchone()[0]
    kpi = {
        "pagar": c.execute("SELECT COALESCE(SUM(comissao),0) FROM indicacoes WHERE status='liberada'").fetchone()[0],
        "mes": c.execute("SELECT COUNT(*) FROM indicacoes WHERE criado_em>=?", (ini_mes,)).fetchone()[0],
        "conv": round(conv / tot * 100) if tot else 0,
        "pago_ano": c.execute("SELECT COALESCE(SUM(comissao),0) FROM indicacoes WHERE status='paga' AND paga_em>=?",
                              (ini_ano,)).fetchone()[0],
    }
    rank = c.execute("""
      SELECT t.nome, COUNT(i.id) q,
             COALESCE(SUM(CASE WHEN i.status IN ('liberada','paga') THEN i.comissao END),0) v
      FROM tecnicos t LEFT JOIN indicacoes i ON i.tecnico_id=t.id AND i.criado_em>=?
      WHERE t.ativo=1 GROUP BY t.id ORDER BY q DESC, t.nome""", (ini_ano,)).fetchall()
    mx = max([r["q"] for r in rank] + [1])
    fluxo = {s: c.execute("SELECT COUNT(*) FROM indicacoes WHERE status=?", (s,)).fetchone()[0] for s in STATUS}
    ult = c.execute("SELECT * FROM log_sync ORDER BY id DESC LIMIT 1").fetchone()
    conf = cfg()
    return render_template("painel.html", kpi=kpi, rank=rank, mx=mx, fluxo=fluxo, ult=ult,
                           titulo=f"{MESES_LONGOS[d.month - 1].capitalize()} de {d.year}",
                           pct=int(float(conf["pct"]) * 100), sgp_ok=bool(conf.get("sgp_token")),
                           ex_conta=conf.get("ex_conta") == "1")


# ---------------- verificação de CPF ----------------
def verificar_cpf(cpf, tardio=False):
    """Retorna dict {ok, tipo, msg, contratos} — tipo: novo | ex | ativo | tardio | duplicado | invalido | erro.

    tardio=True (só administrador): o cliente já foi cadastrado no SGP antes da indicação ser registrada;
    nesse caso um cliente ativo é aceito e o contrato ativo passa a ser o da indicação."""
    d = so_digitos(cpf)
    if len(d) not in (11, 14):
        return {"ok": False, "tipo": "invalido", "msg": "Digite um CPF (11 números) ou CNPJ (14 números)."}
    dup = db().execute("SELECT i.criado_em, t.nome FROM indicacoes i JOIN tecnicos t ON t.id=i.tecnico_id "
                       "WHERE i.cpf=?", (d,)).fetchone()
    if dup:
        return {"ok": False, "tipo": "duplicado",
                "msg": f"Este CPF já foi indicado em {dmy(dup['criado_em'])} por {dup['nome']}. A primeira indicação vale."}
    conf = cfg()
    try:
        tipo, cs = sgp_cliente(conf).situacao(d)
    except SGPError as e:
        return {"ok": False, "tipo": "erro", "msg": f"Não foi possível consultar o SGP agora. {e}"}
    if tipo == "ativo":
        if tardio:
            return {"ok": True, "tipo": "tardio", "contratos": cs, **_dados(cs),
                    "msg": "Cliente ativo no SGP. Será registrado como indicação manual, e o contrato ativo "
                           "será considerado o da indicação."}
        return {"ok": False, "tipo": "ativo", "contratos": cs,
                "msg": "Já é cliente ativo no SGP. Se a secretária já fez o cadastro, marque a opção "
                       "“Cliente já foi cadastrado no SGP”."}
    if tipo == "ex":
        if conf.get("ex_conta") != "1":
            return {"ok": False, "tipo": "ex", "msg": "Ex-cliente no SGP. Pela regra atual, não conta como indicação.", "contratos": cs}
        return {"ok": True, "tipo": "ex", "msg": "Ex-cliente no SGP (contrato antigo encerrado). Conta como indicação de retorno.", "contratos": cs,
                **_dados(cs)}
    if tipo == "pendente":
        antigo = any(not c["pendente"] for c in cs)
        return {"ok": True, "tipo": "pendente", "contratos": cs, **_dados(cs), "retorno": antigo,
                "msg": ("Ex-cliente com contrato novo no SGP, aguardando ativação. Pode registrar (conta como retorno)."
                        if antigo else "Cliente novo, já cadastrado no SGP e aguardando ativação. Pode registrar.")}
    return {"ok": True, "tipo": "novo", "msg": "Não encontrado no SGP. Cliente novo, pode registrar.", "contratos": []}


def _dados(cs):
    """Nome, telefone e endereço do cliente no SGP (do contrato ativo, se houver)."""
    ordem = sorted(cs, key=lambda c: 0 if c["status"] in (1, 4) else 1)
    def prim(k):
        return next((c.get(k) for c in ordem if c.get(k)), "")
    return {"nome": prim("nome"), "telefone": prim("telefone"), "endereco": prim("endereco")}


def registrar(tecnico_id, cliente, cpf, telefone, endereco, origem, forcar=False,
              tardio=False, ref_data=None, obs=None):
    obs = (obs or "").strip()
    if tardio and not obs:
        return {"ok": False, "tipo": "invalido", "msg": "Escreva uma observação para a indicação manual."}
    v = verificar_cpf(cpf, tardio=tardio)
    if not v["ok"] and not (forcar and v["tipo"] == "erro"):
        return v
    cs = v.get("contratos", [])
    if tardio:
        # só os contratos encerrados são "antigos"; o ativo (ou o novo aguardando ativação) é o da indicação
        velhos = [c for c in cs if c["status"] not in (1, 4) and not c.get("pendente")]
    else:
        # o contrato novo aguardando ativação NÃO é antigo: quando ele ativar, a indicação avança
        velhos = [c for c in cs if not c.get("pendente")]
    antigos = ",".join(c["id"] for c in velhos)
    retorno = 1 if (v["tipo"] == "ex" or v.get("retorno") or (tardio and velhos)) else 0
    if v["tipo"] == "erro":
        obs = (obs + " " if obs else "") + "Registrada sem consulta ao SGP (SGP indisponível)."
    ref = ref_data if (tardio and ref_data) else hoje().isoformat()
    db().execute("""INSERT INTO indicacoes(tecnico_id, cliente, cpf, telefone, endereco, criado_em, status,
                    retorno, contratos_antigos, origem, obs, manual, ref_data)
                    VALUES (?,?,?,?,?,?, 'indicado', ?,?,?,?,?,?)""",
                 (tecnico_id, cliente.strip() or v.get("nome") or "", so_digitos(cpf),
                  telefone.strip() or v.get("telefone") or "", endereco.strip() or v.get("endereco") or "",
                  hoje().isoformat(), retorno, antigos, origem, obs or None,
                  1 if tardio else 0, ref))
    db().commit()
    return {"ok": True, "tipo": v["tipo"], "msg": v["msg"]}


@app.route("/api/verificar-cpf")
@login_req
def api_verificar():
    v = verificar_cpf(request.args.get("cpf", ""), tardio=request.args.get("tardio") == "1")
    v.pop("contratos", None)
    return jsonify(v)


# ---------------- indicações ----------------
@app.route("/indicacoes")
@login_req
def indicacoes():
    q, ft, fs = (request.args.get(x, "").strip() for x in ("q", "tec", "st"))
    sql = "SELECT i.*, t.nome tec FROM indicacoes i JOIN tecnicos t ON t.id=i.tecnico_id WHERE 1=1"
    p = []
    if q:
        sql += " AND (i.cliente LIKE ? OR i.cpf LIKE ? OR t.nome LIKE ?)"
        p += [f"%{q}%", f"%{so_digitos(q) or q}%", f"%{q}%"]
    if ft:
        sql += " AND i.tecnico_id=?"
        p.append(ft)
    if fs in STATUS:
        sql += " AND i.status=?"
        p.append(fs)
    rows = db().execute(sql + " ORDER BY i.criado_em DESC, i.id DESC", p).fetchall()
    tecs = db().execute("SELECT id, nome FROM tecnicos ORDER BY nome").fetchall()
    ult = db().execute("SELECT * FROM log_sync ORDER BY id DESC LIMIT 1").fetchone()
    return render_template("indicacoes.html", rows=rows, tecs=tecs, q=q, ft=ft, fs=fs, ult=ult)


@app.route("/indicacoes/nova", methods=["GET", "POST"])
@login_req
def nova():
    tecs = db().execute("SELECT id, nome FROM tecnicos WHERE ativo=1 ORDER BY nome").fetchall()
    if request.method == "POST":
        f = request.form
        if not f.get("tecnico_id"):
            flash("Escolha o técnico.", "erro")
        else:
            tardio = f.get("tardio") == "1"
            data_sgp = f.get("data_sgp", "").strip()
            try:
                data_sgp = date.fromisoformat(data_sgp).isoformat() if data_sgp else None
            except ValueError:
                data_sgp = None
            r = registrar(int(f["tecnico_id"]), f.get("cliente", ""), f.get("cpf", ""), f.get("telefone", ""),
                          f.get("endereco", ""), "admin", forcar=f.get("forcar") == "1",
                          tardio=tardio, ref_data=data_sgp, obs=f.get("obs", ""))
            if r["ok"]:
                flash("Indicação registrada. " + r["msg"], "ok")
                return redirect(url_for("indicacoes"))
            flash(r["msg"], "erro")
    return render_template("nova.html", tecs=tecs, f=request.form, hoje=hoje().isoformat())


@app.route("/indicacoes/<int:iid>", methods=["GET", "POST"])
@login_req
def editar(iid):
    c = db()
    i = c.execute("SELECT i.*, t.nome tec FROM indicacoes i JOIN tecnicos t ON t.id=i.tecnico_id WHERE i.id=?",
                  (iid,)).fetchone() or abort(404)
    if request.method == "POST":
        f = request.form
        if g.perfil != "admin":
            if f.get("acao") == "excluir":
                flash("Só administradores excluem indicações.", "erro")
                return redirect(url_for("editar", iid=iid))
            c.execute("UPDATE indicacoes SET cliente=?, telefone=?, endereco=?, obs=? WHERE id=?",
                      (f.get("cliente", "").strip(), f.get("telefone", "").strip(), f.get("endereco", "").strip(),
                       f.get("obs", "").strip() or None, iid))
            c.commit()
            flash("Indicação atualizada.", "ok")
            return redirect(url_for("indicacoes"))
        if f.get("acao") == "excluir":
            c.execute("DELETE FROM indicacoes WHERE id=?", (iid,))
            c.commit()
            flash("Indicação excluída.", "ok")
            return redirect(url_for("indicacoes"))
        st = f.get("status") if f.get("status") in STATUS else i["status"]
        valor = _num(f.get("valor_fatura"))
        com = _num(f.get("comissao"))
        if valor is not None and com is None:
            com = round(valor * float(cfg()["pct"]), 2)
        lib = i["liberada_em"] or (hoje().isoformat() if st in ("liberada", "paga") else None)
        paga_em, mes = i["paga_em"], i["mes_pago"]
        if st == "paga" and not paga_em:
            paga_em, mes = hoje().isoformat(), mes_ref()
        if st != "paga":
            paga_em = mes = None
        if st in ("liberada", "paga") and com is None:
            flash("Para liberar ou pagar, informe o valor da fatura ou da comissão.", "erro")
            return redirect(url_for("editar", iid=iid))
        c.execute("""UPDATE indicacoes SET cliente=?, telefone=?, endereco=?, tecnico_id=?, status=?,
                     contrato_id=?, valor_fatura=?, comissao=?, liberada_em=?, paga_em=?, mes_pago=?, obs=?,
                     retorno=?, cancelou=?, ref_data=? WHERE id=?""",
                  (f.get("cliente", "").strip(), f.get("telefone", "").strip(), f.get("endereco", "").strip(),
                   int(f.get("tecnico_id") or i["tecnico_id"]), st, f.get("contrato_id", "").strip() or None,
                   valor, com, lib if st in ("liberada", "paga") else None, paga_em, mes,
                   f.get("obs", "").strip() or None, 1 if f.get("retorno") else 0,
                   1 if f.get("cancelou") else 0, _data(f.get("ref_data")) or i["ref_data"], iid))
        c.commit()
        flash("Indicação atualizada.", "ok")
        return redirect(url_for("indicacoes"))
    tecs = c.execute("SELECT id, nome FROM tecnicos ORDER BY nome").fetchall()
    return render_template("editar.html", i=i, tecs=tecs)


def _data(s):
    try:
        return date.fromisoformat((s or "").strip()).isoformat()
    except ValueError:
        return None


def _num(s):
    if s is None or str(s).strip() == "":
        return None
    s = str(s).replace("R$", "").replace("%", "").strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return round(float(s), 2)
    except ValueError:
        return None


# ---------------- sincronização com o SGP ----------------
_sync_lock = threading.Lock()


def sincronizar():
    if not _sync_lock.acquire(blocking=False):
        return {"ok": False, "resumo": "Já existe uma sincronização em andamento."}
    c = conectar()
    try:
        conf = cfg(c)
        try:
            s = sgp_cliente(conf)
        except SGPError as e:
            return _log(c, False, str(e))
        pct = float(conf["pct"])
        inst = lib = canc = erros = 0
        agora = datetime.now().isoformat(timespec="minutes")
        for i in c.execute("SELECT * FROM indicacoes WHERE status IN ('indicado','ativo','liberada')").fetchall():
            try:
                cs = s.contratos(i["cpf"])
                antigos = set(filter(None, (i["contratos_antigos"] or "").split(",")))
                st, contrato = i["status"], i["contrato_id"]
                if st == "indicado":
                    novos = [x for x in cs if x["status"] in (1, 4) and x["id"] not in antigos]
                    if novos:
                        contrato, st = novos[0]["id"], "ativo"
                        inst += 1
                        c.execute("UPDATE indicacoes SET status='ativo', contrato_id=?, "
                                  "cliente=COALESCE(NULLIF(cliente,''), ?) WHERE id=?",
                                  (contrato, novos[0]["nome"], i["id"]))
                if st == "ativo":
                    desde = date.fromisoformat((i["ref_data"] or i["criado_em"])[:10])
                    t = s.primeira_mensalidade(i["cpf"], contrato, desde=desde)
                    if t and t["pago"] and t["valor"]:
                        lib += 1
                        c.execute("UPDATE indicacoes SET status='liberada', valor_fatura=?, comissao=?, "
                                  "liberada_em=? WHERE id=?",
                                  (t["valor"], round(t["valor"] * pct, 2),
                                   (t["data_pagamento"] or hoje()).isoformat(), i["id"]))
                if st == "liberada" and contrato and not i["cancelou"]:
                    if any(x["id"] == contrato and x["status"] == 2 for x in cs):
                        canc += 1
                        c.execute("UPDATE indicacoes SET cancelou=1 WHERE id=?", (i["id"],))
                c.execute("UPDATE indicacoes SET ultimo_sync=?, erro_sync=NULL WHERE id=?", (agora, i["id"]))
            except SGPError as e:
                erros += 1
                c.execute("UPDATE indicacoes SET ultimo_sync=?, erro_sync=? WHERE id=?", (agora, str(e), i["id"]))
            c.commit()
        partes = [f"{inst} instalação(ões) detectada(s)", f"{lib} comissão(ões) liberada(s)"]
        if canc:
            partes.append(f"{canc} cancelamento(s) depois da liberação (comissão mantida)")
        if erros:
            partes.append(f"{erros} erro(s) de consulta")
        return _log(c, erros == 0, "; ".join(partes) + ".")
    finally:
        c.close()
        _sync_lock.release()


def _log(c, ok, resumo):
    c.execute("INSERT INTO log_sync(quando, ok, resumo) VALUES (?,?,?)",
              (datetime.now().isoformat(timespec="minutes"), 1 if ok else 0, resumo))
    c.execute("DELETE FROM log_sync WHERE id NOT IN (SELECT id FROM log_sync ORDER BY id DESC LIMIT 200)")
    c.commit()
    return {"ok": ok, "resumo": resumo}


@app.route("/sincronizar", methods=["POST"])
@login_req
def sincronizar_agora():
    r = sincronizar()
    flash(("SGP consultado: " if r["ok"] else "Sincronização com problemas: ") + r["resumo"],
          "ok" if r["ok"] else "erro")
    return redirect(request.form.get("voltar") or url_for("indicacoes"))


def _agendador():
    time.sleep(20)
    while True:
        try:
            c = conectar()
            conf = cfg(c)
            ult = c.execute("SELECT quando FROM log_sync ORDER BY id DESC LIMIT 1").fetchone()
            c.close()
            minutos = int(conf.get("sync_minutos") or 1440)
            vencido = (not ult or datetime.now() - datetime.fromisoformat(ult["quando"]) >= timedelta(minutes=minutos))
            # diária: roda a partir das 06:00
            if minutos >= 1440 and datetime.now().hour < 6:
                vencido = False
            if conf.get("sgp_token") and vencido:
                sincronizar()
        except Exception as e:  # nunca derrubar a thread
            print("agendador:", e, flush=True)
        time.sleep(60)


# ---------------- fechamento ----------------
@app.route("/fechamento")
@admin_req
def fechamento():
    c = db()
    lib = c.execute("""SELECT i.*, t.nome tec, t.pix FROM indicacoes i JOIN tecnicos t ON t.id=i.tecnico_id
                       WHERE i.status='liberada' ORDER BY t.nome, i.liberada_em""").fetchall()
    grupos = {}
    for r in lib:
        gp = grupos.setdefault(r["tecnico_id"], {"nome": r["tec"], "pix": r["pix"], "id": r["tecnico_id"],
                                                 "itens": [], "total": 0})
        gp["itens"].append(r)
        gp["total"] += r["comissao"] or 0
    hist = c.execute("""SELECT i.mes_pago, t.nome, COUNT(*) q, SUM(i.comissao) v, MAX(i.paga_em) dt
                        FROM indicacoes i JOIN tecnicos t ON t.id=i.tecnico_id WHERE i.status='paga'
                        GROUP BY i.mes_pago, t.id ORDER BY dt DESC, t.nome LIMIT 120""").fetchall()
    d = hoje()
    return render_template("fechamento.html", grupos=list(grupos.values()),
                           total=sum(gp["total"] for gp in grupos.values()), hist=hist,
                           mes=MESES_LONGOS[d.month - 1])


@app.route("/fechamento/pagar/<int:tid>", methods=["POST"])
@admin_req
def pagar(tid):
    n = db().execute("UPDATE indicacoes SET status='paga', paga_em=?, mes_pago=? "
                     "WHERE tecnico_id=? AND status='liberada'", (hoje().isoformat(), mes_ref(), tid)).rowcount
    db().commit()
    t = db().execute("SELECT nome FROM tecnicos WHERE id=?", (tid,)).fetchone()
    flash(f"Pagamento registrado para {t['nome'] if t else 'o técnico'} ({n} indicação(ões)).", "ok")
    return redirect(url_for("fechamento"))


# ---------------- técnicos ----------------
def _codigo():
    return secrets.token_urlsafe(9)


@app.route("/tecnicos", methods=["GET", "POST"])
@login_req
def tecnicos():
    c = db()
    if request.method == "POST":
        if g.perfil != "admin":
            flash("Só administradores alteram técnicos.", "erro")
            return redirect(url_for("tecnicos"))
        f = request.form
        acao = f.get("acao", "novo")
        if acao == "novo":
            if not f.get("nome", "").strip():
                flash("Informe o nome do técnico.", "erro")
            else:
                c.execute("INSERT INTO tecnicos(nome, telefone, pix, codigo) VALUES (?,?,?,?)",
                          (f["nome"].strip(), f.get("telefone", "").strip(), f.get("pix", "").strip(), _codigo()))
                flash("Técnico adicionado.", "ok")
        elif acao == "salvar":
            c.execute("UPDATE tecnicos SET nome=?, telefone=?, pix=? WHERE id=?",
                      (f.get("nome", "").strip(), f.get("telefone", "").strip(), f.get("pix", "").strip(), f["id"]))
            flash("Técnico atualizado.", "ok")
        elif acao == "ativo":
            c.execute("UPDATE tecnicos SET ativo=1-ativo WHERE id=?", (f["id"],))
            flash("Situação do técnico alterada.", "ok")
        elif acao == "novo_link":
            c.execute("UPDATE tecnicos SET codigo=? WHERE id=?", (_codigo(), f["id"]))
            flash("Link novo gerado. O link antigo parou de funcionar.", "ok")
        c.commit()
        return redirect(url_for("tecnicos"))
    tecs = c.execute("""SELECT t.*, COUNT(i.id) qtd,
          SUM(CASE WHEN i.status!='indicado' THEN 1 ELSE 0 END) conv,
          COALESCE(SUM(CASE WHEN i.status='paga' THEN i.comissao END),0) recebido
          FROM tecnicos t LEFT JOIN indicacoes i ON i.tecnico_id=t.id GROUP BY t.id
          ORDER BY t.ativo DESC, t.nome""").fetchall()
    return render_template("tecnicos.html", tecs=tecs, base=request.host_url.rstrip("/"))


# ---------------- portal do técnico (link pessoal, sem senha) ----------------
def _tec_por_codigo(codigo):
    t = db().execute("SELECT * FROM tecnicos WHERE codigo=? AND ativo=1", (codigo,)).fetchone()
    if not t:
        abort(404)
    return t


@app.route("/t/<codigo>", methods=["GET", "POST"])
def portal(codigo):
    t = _tec_por_codigo(codigo)
    if request.method == "POST":
        if _limitar("tec:" + codigo, max_=20, janela=600):
            flash("Muitas tentativas. Aguarde alguns minutos.", "erro")
        else:
            f = request.form
            r = registrar(t["id"], f.get("cliente", ""), f.get("cpf", ""), f.get("telefone", ""),
                          f.get("endereco", ""), "tecnico")
            if r["ok"]:
                flash("Indicação registrada! Você acompanha o andamento aqui embaixo.", "ok")
                return redirect(url_for("portal", codigo=codigo))
            flash(r["msg"], "erro")
    rows = db().execute("SELECT * FROM indicacoes WHERE tecnico_id=? ORDER BY criado_em DESC, id DESC LIMIT 100",
                        (t["id"],)).fetchall()
    soma = {s: sum((r["comissao"] or 0) for r in rows if r["status"] == s) for s in ("liberada", "paga")}
    return render_template("portal.html", t=t, rows=rows, soma=soma, f=request.form,
                           pct=int(float(cfg()["pct"]) * 100))


@app.route("/t/<codigo>/verificar")
def portal_verificar(codigo):
    _tec_por_codigo(codigo)
    if _limitar("tecv:" + codigo, max_=30, janela=600):
        return jsonify({"ok": False, "tipo": "erro", "msg": "Muitas consultas. Aguarde alguns minutos."})
    v = verificar_cpf(request.args.get("cpf", ""))
    # o técnico não vê nome nem contratos do SGP
    return jsonify({"ok": v["ok"], "tipo": v["tipo"], "msg": v["msg"]})


# ---------------- configurações ----------------
@app.route("/config", methods=["GET", "POST"])
@admin_req
def config():
    c = db()
    if request.method == "POST":
        f = request.form
        if f.get("acao") == "sgp":
            url = f.get("sgp_url", "").strip().rstrip("/")
            if not url.startswith(("http://", "https://")):
                flash("O endereço precisa começar com https:// (ou http://).", "erro")
                return redirect(url_for("config"))
            kv = {"sgp_url": url, "sgp_app": f.get("sgp_app", "").strip(),
                  "sgp_ep_cliente": f.get("sgp_ep_cliente", "").strip() or DEFAULTS["sgp_ep_cliente"],
                  "sgp_ep_titulos": f.get("sgp_ep_titulos", "").strip() or DEFAULTS["sgp_ep_titulos"],
                  "sgp_formato": "form" if f.get("sgp_formato") == "form" else "json",
                  "sgp_timeout": str(int(f.get("sgp_timeout") or 30)),
                  "sync_minutos": str(int(f.get("sync_minutos") or 1440))}
            if f.get("sgp_token", "").strip():
                kv["sgp_token"] = f["sgp_token"].strip()
            set_cfg(c, **kv)
            flash("Configuração do SGP salva.", "ok")
        elif f.get("acao") == "regras":
            pct = _num(f.get("pct"))
            if pct is None or not 0 < pct <= 100:
                flash("Percentual inválido.", "erro")
            else:
                set_cfg(c, pct=str(pct / 100), ex_conta="1" if f.get("ex_conta") else "0")
                flash("Regras salvas. Valem para as próximas comissões liberadas.", "ok")
        return redirect(url_for("config"))
    conf = cfg()
    tok = conf.get("sgp_token") or ""
    logs = c.execute("SELECT * FROM log_sync ORDER BY id DESC LIMIT 10").fetchall()
    return render_template("config.html", conf=conf, tok_fim=tok[-4:] if tok else "",
                           pct=round(float(conf["pct"]) * 100, 2), logs=logs)


@app.route("/config/testar", methods=["POST"])
@admin_req
def testar():
    conf = cfg()
    f = request.form
    for k in ("sgp_url", "sgp_app", "sgp_token", "sgp_ep_cliente", "sgp_formato"):
        if f.get(k, "").strip():
            conf[k] = f[k].strip().rstrip("/") if k == "sgp_url" else f[k].strip()
    cpf = so_digitos(f.get("cpf_teste", ""))
    try:
        s = sgp_cliente(conf)
        if cpf:
            cs = s.contratos(cpf)
            return jsonify({"ok": True, "msg": f"Conectado. O CPF de teste tem {len(cs)} contrato(s) no SGP."})
        s.bruto_cliente("00000000000")
        return jsonify({"ok": True, "msg": "Conectado: o SGP aceitou o token e o app."})
    except SGPError as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/diagnostico")
@admin_req
def diagnostico():
    cpf = so_digitos(request.args.get("cpf", ""))
    res = {}
    if cpf:
        try:
            s = sgp_cliente(cfg())
            for nome, fn in (("consultacliente", s.bruto_cliente), ("titulos", s.bruto_titulos)):
                try:
                    res[nome] = json.dumps(fn(cpf), ensure_ascii=False, indent=2)[:60000]
                except SGPError as e:
                    res[nome] = f"ERRO: {e}"
            try:
                res["interpretado"] = json.dumps({"situacao": s.situacao(cpf)[0], "contratos": s.contratos(cpf),
                                                  "titulos": s.titulos(cpf)},
                                                 ensure_ascii=False, indent=2, default=str)
            except SGPError as e:
                res["interpretado"] = f"ERRO: {e}"
        except SGPError as e:
            res["erro"] = str(e)
    return render_template("diagnostico.html", cpf=cpf, res=res)


# ---------------- início ----------------
init_db()
if os.environ.get("SYNC_THREAD", "1") == "1":
    threading.Thread(target=_agendador, daemon=True, name="sync").start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
