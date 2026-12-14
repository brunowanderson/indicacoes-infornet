"""Cliente da API do SGP (TSMX), autenticação por Token + App.

Somente leitura. Endpoints usados (configuráveis na tela de Configurações):
  - consultacliente: POST /api/ura/consultacliente/  {app, token, cpfcnpj} -> {"contratos": [...]}
  - titulos:         POST /api/ura/titulos/          {app, token, cpfcnpj} -> lista de títulos

Os nomes dos campos variam entre versões do SGP, por isso a leitura é tolerante
(procura vários nomes possíveis). A tela "Diagnóstico" mostra a resposta bruta
para ajustar caso algo não seja reconhecido.
"""
import re
from datetime import date, datetime

import requests


class SGPError(Exception):
    pass


def so_digitos(s):
    return re.sub(r"\D", "", s or "")


def fmt_cpf(d):
    d = so_digitos(d)
    if len(d) == 11:
        return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    return d


def _norm(k):
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


def pick(d, *nomes, default=None):
    """Pega o primeiro campo existente e não vazio, ignorando maiúsculas e _."""
    if not isinstance(d, dict):
        return default
    idx = {_norm(k): v for k, v in d.items()}
    for n in nomes:
        v = idx.get(_norm(n))
        if v not in (None, "", [], {}):
            return v
    return default


def to_float(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("R$", "").strip()
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


DIAS_CONTRATO_NOVO = 60  # contrato Inativo cadastrado há até 60 dias = cliente novo aguardando ativação


def to_date(v):
    if not v:
        return None
    s = str(v).strip()[:10]
    for f in ("%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def _primeira_lista(obj, chaves=()):
    """Acha a lista de registros dentro da resposta, onde quer que esteja."""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in chaves:
            v = pick(obj, k)
            if isinstance(v, list):
                return v
        for v in obj.values():
            if isinstance(v, list) and (not v or isinstance(v[0], dict)):
                return v
        for v in obj.values():
            if isinstance(v, dict):
                r = _primeira_lista(v, chaves)
                if r:
                    return r
    return []


def _texto(v):
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return ", ".join(t for t in (_texto(x) for x in v) if t)
    if isinstance(v, dict):
        num = pick(v, "numero", "telefone", "fone", "celular", "contato")
        if num and not pick(v, "logradouro", "rua", "endereco"):
            return _texto(num)
        partes = [pick(v, "logradouro", "rua", "endereco", "end"), pick(v, "numero", "num"),
                  pick(v, "complemento"), pick(v, "bairro"), pick(v, "cidade", "municipio")]
        return " · ".join(str(x).strip() for x in partes if x not in (None, "") and str(x).strip())
    return str(v).strip()


def contato(*objs):
    """Telefone e endereço do cliente, procurando nos nomes de campo mais comuns do SGP."""
    tel = end = ""
    for o in objs:
        if not isinstance(o, dict):
            continue
        cli = pick(o, "cliente")
        fontes = [o] + ([cli] if isinstance(cli, dict) else [])
        for f in fontes:
            tel = tel or _texto(pick(f, "celular", "telefoneCelular", "telefones", "telefone", "fone", "contatos"))
            end = end or _texto(pick(f, "enderecoInstalacao", "endereco_instalacao", "endereco", "enderecos",
                                     "logradouro"))
            if not end and pick(f, "endereco_logradouro", "endereco_bairro"):
                # formato do SGP: endereco_logradouro, endereco_numero, endereco_complemento, endereco_bairro...
                rua = ", ".join(str(x).strip() for x in (pick(f, "endereco_logradouro"), pick(f, "endereco_numero"))
                               if x not in (None, "") and str(x).strip())
                partes = [rua, pick(f, "endereco_complemento"), pick(f, "endereco_bairro"), pick(f, "endereco_cidade")]
                end = " \u00b7 ".join(str(x).strip() for x in partes if x not in (None, "") and str(x).strip())
            if not end and pick(f, "bairro"):
                end = _texto(f)
    return tel[:60], end[:160]


class SGP:
    def __init__(self, url, app, token, ep_cliente="/api/ura/consultacliente/",
                 ep_titulos="/api/ura/titulos/", formato="json", timeout=30):
        if not (url and app and token):
            raise SGPError("SGP não configurado. Preencha endereço, app e token em Configurações.")
        self.url = url.rstrip("/")
        self.app = app
        self.token = token
        self.ep_cliente = ep_cliente
        self.ep_titulos = ep_titulos
        self.formato = formato
        self.timeout = timeout

    def _post(self, ep, **params):
        body = {"app": self.app, "token": self.token, **params}
        url = self.url + ep
        try:
            if self.formato == "form":
                r = requests.post(url, data=body, timeout=self.timeout)
            else:
                r = requests.post(url, json=body, timeout=self.timeout)
        except requests.RequestException as e:
            raise SGPError(f"Não consegui acessar {self.url}: {e.__class__.__name__}. "
                           "Confira o endereço e se este servidor alcança o SGP (VPN/firewall).")
        if r.status_code == 403:
            raise SGPError("O SGP recusou o acesso: confira o token e o nome do app.")
        if r.status_code == 404:
            raise SGPError(f"Endereço não encontrado no SGP: {ep}. Confira o endpoint em Configurações.")
        try:
            data = r.json()
        except ValueError:
            raise SGPError(f"O SGP respondeu algo que não é JSON (HTTP {r.status_code}).")
        if r.status_code >= 400:
            msg = pick(data, "detail", "msg", "mensagem", default=f"HTTP {r.status_code}")
            raise SGPError(f"O SGP respondeu com erro: {msg}")
        return data

    # ---- respostas brutas (para o Diagnóstico) ----
    def bruto_cliente(self, cpf):
        return self._post(self.ep_cliente, cpfcnpj=fmt_cpf(cpf))

    def bruto_titulos(self, cpf):
        return self._post(self.ep_titulos, cpfcnpj=fmt_cpf(cpf))

    # ---- leitura interpretada ----
    def contratos(self, cpf):
        data = self.bruto_cliente(cpf)
        out = []
        for c in _primeira_lista(data, ("contratos",)):
            tel, end = contato(c, data)
            st = pick(c, "contratoStatus", "status", "statusContrato")
            st_txt = str(pick(c, "contratoStatusDisplay", "statusDisplay", "status_display", default=st) or "")
            try:
                st_num = int(st)
            except (TypeError, ValueError):
                low = st_txt.lower()
                st_num = 1 if "ativ" in low and "inativ" not in low else (4 if "suspen" in low else 2)
            cad = to_date(pick(c, "dataCadastro", "data_cadastro", "cadastro"))
            # No SGP o contrato novo nasce "Inativo" e só vira "Ativo" na instalação.
            pendente = st_num == 2 and bool(cad) and (date.today() - cad).days <= DIAS_CONTRATO_NOVO
            out.append({
                "id": str(pick(c, "contratoId", "contrato", "id", default="")),
                "cadastro": cad.isoformat() if cad else "",
                "pendente": pendente,
                "status": st_num,            # 1=Ativo, 2=Inativo, 4=Suspenso
                "status_txt": st_txt,
                "nome": str(pick(c, "razaoSocial", "nome", "nomeCliente", default="") or ""),
                "telefone": tel,
                "endereco": end,
            })
        return out

    def situacao(self, cpf):
        """'novo' (não está no SGP), 'pendente' (contrato novo aguardando ativação),
        'ex' (só contratos antigos encerrados) ou 'ativo' (ativo ou suspenso)."""
        cs = self.contratos(cpf)
        if not cs:
            return "novo", cs
        if any(c["status"] in (1, 4) for c in cs):
            return "ativo", cs
        if any(c["pendente"] for c in cs):
            return "pendente", cs
        return "ex", cs

    def titulos(self, cpf):
        data = self.bruto_titulos(cpf)
        out = []
        for t in _primeira_lista(data, ("titulos", "faturas", "links")):
            st_txt = str(pick(t, "statusDisplay", "status_display", "situacao", "status", default="")).lower()
            dpag = to_date(pick(t, "dataPagamento", "data_pagamento", "pagamento", "dataBaixa",
                                "data_baixa", "pagoEm", "dataCredito"))
            pago = bool(dpag) or any(w in st_txt for w in ("pago", "quitado", "baixado", "liquidado"))
            if any(w in st_txt for w in ("aberto", "cancelad", "vencido")) and not dpag:
                pago = False
            cancelado = "cancel" in st_txt or bool(to_date(pick(t, "dataCancelamento", "data_cancelamento")))
            out.append({
                "id": str(pick(t, "id", "titulo", "tituloId", "nossoNumero", default="")),
                "contrato": str(pick(t, "contrato", "contratoId", "clienteContrato", default="")),
                "vencimento": to_date(pick(t, "vencimento", "dataVencimento", "data_vencimento",
                                           "vencimentoOriginal")),
                "valor": to_float(pick(t, "valorOriginal", "valor_original", "valor", "valorTitulo")),
                "pago": pago and not cancelado,
                "cancelado": cancelado,
                "data_pagamento": dpag,
            })
        return out

    def primeira_mensalidade(self, cpf, contrato_id=None, desde=None):
        """Primeira fatura do contrato (por vencimento). Ignora títulos antigos de ex-cliente."""
        ts = [t for t in self.titulos(cpf) if not t["cancelado"]]  # fatura cancelada não conta
        if contrato_id:
            do_contrato = [t for t in ts if t["contrato"] == str(contrato_id)]
            if do_contrato or any(t["contrato"] for t in ts):
                ts = do_contrato
        if desde:
            ts = [t for t in ts if t["vencimento"] and t["vencimento"] >= desde]
        ts = [t for t in ts if t["vencimento"]]
        ts.sort(key=lambda t: t["vencimento"])
        return ts[0] if ts else None
