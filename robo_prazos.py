#!/usr/bin/env python3
"""Robô de prazos — Débora Constantino Advocacia.

Lê no Gmail os e-mails do Recorte Digital OAB/SP e da AASP, extrai cada
publicação, identifica o que deve ser feito e o prazo, calcula o vencimento em
dias úteis, atribui a responsável pelas regras cadastradas no sistema e grava:
  * a coleção "prazos" (aba Prazos & Intimações);
  * a coleção "tarefas" (aba Tarefas / Calendário), uma por prazo;
  * um evento no Google Agenda no dia do vencimento, com a colaboradora convidada.

Uso:
  python robo_prazos.py                     # execução diária (últimos 4 dias)
  python robo_prazos.py --desde 2026-09-22  # carga inicial
  python robo_prazos.py --dry-run           # simula, não grava nada
  python robo_prazos.py --json-local arq.json [...]  # teste offline

Variáveis de ambiente (GitHub Secrets):
  FIREBASE_SA_JSON      conteúdo JSON da conta de serviço do Firebase
  GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET, GMAIL_REFRESH_TOKEN
  AGENDA_ATIVA          "1" para criar eventos no Google Agenda (padrão 1)
"""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from calendario import Calendario  # noqa: E402
from classificador import classificar, norm  # noqa: E402
from publicacoes import buscar_djen, djen_para_pub, parse_email  # noqa: E402

REMETENTES = ["oabsp@recortedigital.adv.br", "intimacoes@info.aasp.org.br", "notificacoes@juridiq.com.br", "jus.br"]
# ordem de preferência quando a mesma publicação chega por mais de uma fonte (texto mais completo primeiro)
PRIORIDADE = {"DJEN": 0, "OAB": 1, "Juridiq": 2, "AASP": 3}
FONTES_PUBLICACAO = ("DJEN", "OAB", "Juridiq", "AASP")
OAB_PADRAO = {"numero": "378037", "uf": "SP"}
FUSO = timezone(timedelta(hours=-3))

REGRAS_PADRAO = [
    {"ordem": 1, "tipo": "final", "valor": "0292", "colaboradoraNome": "Rafaela", "ativo": True,
     "descricao": "Processos do Foro de Jacareí (final 0292)"},
    {"ordem": 2, "tipo": "assunto", "valor": "PISO SALARIAL", "colaboradoraNome": "Amanda", "ativo": True,
     "descricao": "Assunto Piso Salarial"},
    {"ordem": 99, "tipo": "padrao", "valor": "", "colaboradoraNome": "Débora", "ativo": True,
     "descricao": "Todos os demais processos"},
]


def hoje():
    return datetime.now(FUSO).date()


def chave(pub, cls):
    if pub.get("movimento") is not None:  # avisos de movimentação: um registro por processo + evento
        base = "|".join(["mov", pub["fonte"], pub["numero"], str(pub.get("evento", "")),
                         norm(pub.get("movimento", ""))[:120], pub["disponibilizacao"].isoformat()])
        return hashlib.sha1(base.encode()).hexdigest()[:20]
    base = "|".join([pub["numero"], pub["disponibilizacao"].isoformat(), cls["tipoprazo"],
                     str(cls.get("dataSessao") or ""), norm(pub["texto"])[:160] if cls["tipoprazo"] != "Julgamento virtual" else ""])
    return hashlib.sha1(base.encode()).hexdigest()[:20]


# ---------------------------------------------------------------- Gmail
def gmail_service():
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    cred = Credentials(None, refresh_token=os.environ["GMAIL_REFRESH_TOKEN"],
                       token_uri="https://oauth2.googleapis.com/token",
                       client_id=os.environ["GMAIL_CLIENT_ID"], client_secret=os.environ["GMAIL_CLIENT_SECRET"],
                       scopes=["https://www.googleapis.com/auth/gmail.readonly",
                               "https://www.googleapis.com/auth/calendar.events"])
    return cred


def _corpo(payload):
    textos, htmls = [], []

    def walk(p):
        mt = p.get("mimeType", "")
        data = p.get("body", {}).get("data")
        if data:
            cab = {h["name"].lower(): h["value"] for h in p.get("headers", [])}
            m_cs = re.search(r'charset="?([\w\-]+)', cab.get("content-type", ""), re.I)
            cs = (m_cs.group(1) if m_cs else "utf-8").lower()
            bruto = base64.urlsafe_b64decode(data + "==")
            try:
                s = bruto.decode(cs)
            except (LookupError, UnicodeDecodeError):
                try:
                    s = bruto.decode("utf-8")
                except UnicodeDecodeError:
                    s = bruto.decode("latin-1")  # tribunais que enviam em ISO-8859-1 sem declarar
            (textos if mt == "text/plain" else htmls if mt == "text/html" else textos).append(s)
        for c in p.get("parts", []) or []:
            walk(c)
    walk(payload)
    return "\n".join(textos), "\n".join(htmls)


RITMO = {"pausa": 0.15}  # pausa entre e-mails; aumenta sozinha se o Gmail reclamar do volume


def _executar(req, descricao=""):
    """Executa uma chamada à API do Google respeitando o limite por minuto (espera e tenta de novo)."""
    import time
    from googleapiclient.errors import HttpError
    espera = 2
    for tentativa in range(7):
        try:
            return req.execute()
        except HttpError as e:
            status = getattr(e.resp, "status", 0)
            limite = status in (429, 500, 503) or (status == 403 and "rateLimitExceeded" in str(e)
                                                   or "Quota exceeded" in str(e))
            if not limite or tentativa == 6:
                raise
            RITMO["pausa"] = min(max(RITMO["pausa"] * 2, 1.0), 3.0)
            print("Gmail: limite de consultas atingido %s; aguardando %ss (novo ritmo: 1 e-mail a cada %.1fs)"
                  % (descricao, espera, RITMO["pausa"]))
            time.sleep(espera)
            espera = min(espera * 2, 30)


def ler_emails(cred, desde: date, pular=None, lidos=None, limite_seg=13 * 60):
    """Lê os e-mails das fontes. Pula os já processados (pular) e anota em `lidos` os que conseguiu ler.
    Para de baixar ao atingir o limite de tempo; o restante fica para a execução seguinte."""
    import time
    inicio = time.time()
    pular = pular or set()
    from googleapiclient.discovery import build
    svc = build("gmail", "v1", credentials=cred, cache_discovery=False)
    # recibos de protocolo das próprias petições não geram prazo e não precisam ser baixados
    q = "from:(%s) after:%s -subject:(\"Protocolo Eletrônico\") -subject:(\"Petição Intermediária Protocolada\")" % (
        " OR ".join(REMETENTES), (desde - timedelta(days=1)).strftime("%Y/%m/%d"))
    ids, tok = [], None
    while True:
        r = _executar(svc.users().messages().list(userId="me", q=q, maxResults=100, pageToken=tok), "(lista)")
        ids += [m["id"] for m in r.get("messages", [])]
        tok = r.get("nextPageToken")
        if not tok:
            break
    novos_ids = [i for i in ids if i not in pular]
    print("Gmail: %d e-mails encontrados, %d novos a ler" % (len(ids), len(novos_ids)))
    for n, mid in enumerate(novos_ids):
        if time.time() - inicio > limite_seg:
            print("Gmail: limite de tempo; %d e-mails ficam para a próxima execução" % (len(novos_ids) - n))
            RITMO["pendentes"] = len(novos_ids) - n
            break
        time.sleep(RITMO["pausa"])
        try:
            m = _executar(svc.users().messages().get(userId="me", id=mid, format="full"), "(e-mail %s)" % mid)
        except Exception as e:  # um e-mail problemático não interrompe a leitura dos demais
            print("Gmail: não foi possível ler o e-mail %s: %s" % (mid, str(e)[:200]))
            continue
        hdr = {h["name"].lower(): h["value"] for h in m["payload"].get("headers", [])}
        rem = hdr.get("from", "").lower()
        texto, html = _corpo(m["payload"])
        # AASP: o texto simples é mais limpo; demais (OAB, Juridiq, tribunais): o HTML preserva a estrutura
        corpo = (texto or html) if "aasp" in rem else (html or texto)
        quando = datetime.fromtimestamp(int(m.get("internalDate", "0")) / 1000, FUSO).date()
        if lidos is not None:
            lidos[mid] = quando.isoformat()
        yield mid, rem, corpo, hdr.get("subject", ""), quando


# ---------------------------------------------------------------- Firestore
class Banco:
    def __init__(self, dry=False):
        self.dry = dry
        self.db = None
        if os.environ.get("FIREBASE_SA_JSON"):
            import firebase_admin
            from firebase_admin import credentials, firestore
            info = json.loads(os.environ["FIREBASE_SA_JSON"])
            firebase_admin.initialize_app(credentials.Certificate(info))
            self.db = firestore.client()

    def todos(self, col):
        if not self.db:
            return []
        return [dict(d.to_dict(), id=d.id) for d in self.db.collection(col).stream()]

    def get(self, col, doc_id):
        if not self.db:
            return None
        d = self.db.collection(col).document(doc_id).get()
        return dict(d.to_dict(), id=d.id) if d.exists else None

    def set(self, col, doc_id, obj, merge=False):
        if self.dry or not self.db:
            return
        self.db.collection(col).document(doc_id).set(obj, merge=merge)

    def delete(self, col, doc_id):
        if self.dry or not self.db:
            return
        self.db.collection(col).document(doc_id).delete()


# ---------------------------------------------------------------- Atribuição
def localizar_colab(colabs, nome):
    n = norm(nome)
    for c in colabs:
        if n and n in norm(c.get("nome", "")):
            return c
    return {"id": "", "nome": nome, "email": ""}


def atribuir(pub, regras, colabs, fixos_processo):
    num = pub["numero"]
    if num in fixos_processo:  # reatribuição manual anterior para o mesmo processo
        return fixos_processo[num], "Mantida a responsável definida manualmente para este processo"
    alvo = norm(pub.get("assunto", "") + " " + pub.get("texto", "")[:500])
    for r in sorted([r for r in regras if r.get("ativo", True)], key=lambda r: r.get("ordem", 50)):
        tipo, valor = r.get("tipo"), norm(r.get("valor", ""))
        ok = (tipo == "processo" and re.sub(r"\D", "", valor) == re.sub(r"\D", "", num)) or \
             (tipo == "final" and num.endswith(valor.strip())) or \
             (tipo == "assunto" and valor and valor in alvo) or \
             (tipo == "texto" and valor and valor in norm(pub.get("texto", ""))) or \
             (tipo == "padrao")
        if ok:
            c = localizar_colab(colabs, r.get("colaboradoraNome", "")) if not r.get("colaboradoraId") else \
                next((x for x in colabs if x["id"] == r["colaboradoraId"]), {"id": r["colaboradoraId"], "nome": r.get("colaboradoraNome", ""), "email": ""})
            return c, "Regra: " + (r.get("descricao") or tipo + " " + r.get("valor", ""))
    return localizar_colab(colabs, "Débora"), "Regra padrão"


# ---------------------------------------------------------------- Agenda
def evento_agenda(cal_svc, prazo, existente_id=None):
    if not prazo.get("datafinal"):
        return None
    d = date.fromisoformat(prazo["datafinal"])
    titulo = "⚖️ %s · %s · %s" % (prazo["tipoprazo"], prazo["proc"], prazo.get("responsavelNome", ""))
    corpo = {
        "summary": titulo,
        "description": "%s\n\nCliente: %s\nPublicação: %s\nPrazo: %s dia(s) %s\nVencimento: %s\n\n%s\n\nGerado pelo Robô de Prazos." % (
            prazo.get("acao", ""), prazo.get("cliente", ""), prazo.get("pubdata", ""), prazo.get("dias", ""),
            prazo.get("contagem", ""), d.strftime("%d/%m/%Y"), prazo.get("textoIntegral", "")[:1500]),
        "start": {"date": d.isoformat()}, "end": {"date": (d + timedelta(days=1)).isoformat()},
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": 24 * 60 * 2},
                                                         {"method": "email", "minutes": 24 * 60 * 3}]},
        "extendedProperties": {"private": {"prazoId": prazo["id"]}},
    }
    if prazo.get("responsavelEmail") and "deboraewenne" not in prazo["responsavelEmail"]:
        corpo["attendees"] = [{"email": prazo["responsavelEmail"]}]
    if existente_id:
        return cal_svc.events().patch(calendarId="primary", eventId=existente_id, body=corpo,
                                      sendUpdates="all").execute()["id"]
    return cal_svc.events().insert(calendarId="primary", body=corpo, sendUpdates="all").execute()["id"]


# ---------------------------------------------------------------- Principal
def processar(pubs, banco, cal, cal_svc=None, log=print):
    regras = banco.todos("regras_atribuicao") or REGRAS_PADRAO
    colabs = banco.todos("colaboradoras")
    clientes = banco.todos("clientes")
    existentes = {p["id"]: p for p in banco.todos("prazos")}
    fixos = {}
    for p in existentes.values():
        if p.get("responsavelManual") and p.get("proc"):
            fixos[p["proc"]] = {"id": p.get("responsavelId", ""), "nome": p.get("responsavelNome", ""),
                                "email": p.get("responsavelEmail", "")}
    por_proc = {re.sub(r"\D", "", c.get("numproc", "")): c.get("nome", "") for c in clientes if c.get("numproc")}

    def prio(p):
        return next((v for k, v in PRIORIDADE.items() if p["fonte"].startswith(k)), 9)
    pubs.sort(key=prio)
    novos, ignorados, resumo = 0, 0, []
    ja = set()
    # Mesma publicação recebida por mais de uma fonte (OAB, Juridiq, AASP): os textos diferem e geram ids
    # diferentes. Conta quantas publicações já existem por processo + data de publicação e, para cada fonte,
    # só lança as que excederem esse número.
    from collections import Counter, defaultdict
    gravadas = Counter((p.get("proc"), p.get("pubdata")) for p in existentes.values()
                       if p.get("origem") == "robo" and str(p.get("fonte", "")).startswith(FONTES_PUBLICACAO))
    vistas = defaultdict(Counter)
    # registros já lançados como "Ciência" (sem vencimento) que podem ser corrigidos por uma fonte mais completa
    sem_prazo = defaultdict(list)
    for p in existentes.values():
        if p.get("origem") == "robo" and not p.get("datafinal") and not p.get("cumprido"):
            sem_prazo[(p.get("proc"), p.get("pubdata"))].append(p["id"])
    for pub in pubs:
        e_publicacao = pub.get("movimento") is None
        cls = classificar(pub)
        k = chave(pub, cls)
        if k in ja:
            continue
        ja.add(k)
        pid = "pub_" + k
        publicacao = pub["publicacao"] or cal.publicacao(pub["disponibilizacao"])
        venc, inicio = None, None
        if cls.get("dataSessao"):
            # 48h antes do início (00:01) => último dia cheio para protocolar é sessão - 3 dias
            venc = cls["dataSessao"] - timedelta(days=3)
            while not cal.util(venc):
                venc -= timedelta(days=1)
        elif cls.get("dias"):
            inicio = cal.prox_util(publicacao)
            venc = cal.vencimento(publicacao, int(cls["dias"]), cls.get("uteis", True))
        resp, motivo = atribuir(pub, regras, colabs, fixos)
        cliente = por_proc.get(re.sub(r"\D", "", pub["numero"])) or pub.get("cliente") or "(identificar cliente)"
        obs = "; ".join(x for x in [cls.get("obs"), motivo,
                                    "Texto da AASP truncado: conferir íntegra no e-SAJ" if pub.get("truncado") else ""] if x)
        prazo = {
            "id": pid, "cliente": cliente, "proc": pub["numero"],
            "descr": cls["acao"], "pubdata": publicacao.isoformat(),
            "dias": str(cls["dias"]) if cls.get("dias") else "", "datafinal": venc.isoformat() if venc else "",
            "tipoprazo": cls["tipoprazo"], "obs": obs, "cumprido": False,
            "origem": "robo", "fonte": pub["fonte"], "emailId": pub.get("emailId", ""),
            "disponibilizacao": pub["disponibilizacao"].isoformat(),
            "inicioPrazo": inicio.isoformat() if inicio else "",
            "contagem": ("úteis" if cls.get("uteis", True) else "corridos") if cls.get("dias") else "",
            "acao": cls["acao"], "ciencia": bool(cls.get("ciencia")),
            "dataSessao": cls["dataSessao"].isoformat() if cls.get("dataSessao") else "",
            "orgao": pub.get("orgao", ""), "assunto": pub.get("assunto", ""), "classe": pub.get("classe", ""),
            "djenId": pub.get("djenId", ""),
            "textoIntegral": pub["texto"],
            "responsavelId": resp.get("id", ""), "responsavelNome": resp.get("nome", ""),
            "responsavelEmail": resp.get("email", ""), "responsavelManual": False,
            "criadoEm": datetime.now(FUSO).isoformat(timespec="seconds"),
        }
        if e_publicacao:
            par = (pub["numero"], publicacao.isoformat())
            fonte_base = next((k for k in FONTES_PUBLICACAO if pub["fonte"].startswith(k)), pub["fonte"])
            vistas[fonte_base][par] += 1
            if pid in existentes:
                ignorados += 1
                continue
            if vistas[fonte_base][par] <= gravadas[par]:  # já lançada a partir de outra fonte
                if venc and sem_prazo[par]:
                    # a outra fonte registrou sem prazo, mas este texto identifica um prazo: corrige o registro
                    pid = sem_prazo[par].pop(0)
                    prazo["id"] = pid
                    prazo["obs"] = "; ".join(x for x in ["Prazo corrigido com texto do %s" % pub["fonte"], prazo["obs"]] if x)
                else:
                    ignorados += 1
                    continue
            else:
                gravadas[par] += 1
        elif pid in existentes:
            ignorados += 1
            continue
        novos += 1
        resumo.append(prazo)
        if prazo["datafinal"]:
            tid = "tar_" + k
            prazo["tarefaId"] = tid
            interno = cal.menos_uteis(venc, 2)
            if interno < hoje():
                interno = hoje() if venc >= hoje() else venc
            uteis_rest = cal.uteis_entre(hoje(), venc)
            prior = "Urgente" if uteis_rest <= 2 else "Alta" if uteis_rest <= 5 else "Média"
            tarefa = {
                "colaboradoraId": resp.get("id", ""), "colaboradoraNome": resp.get("nome", ""),
                "colaboradoraEmail": resp.get("email", ""),
                "titulo": "%s · %s" % (cls["tipoprazo"], pub["numero"]),
                "descricao": "%s\nCliente: %s\nVencimento fatal: %s (%s dia(s) %s)\n\n%s" % (
                    cls["acao"], cliente, venc.strftime("%d/%m/%Y"), prazo["dias"] or "-", prazo["contagem"],
                    pub["texto"][:800]),
                "prazo": interno.isoformat(), "hora": "", "prioridade": prior,
                "status": "Pendente", "obs": "Prazo interno (2 dias úteis antes do fatal). " + motivo,
                "vinculoTipo": "Prazo", "vinculoId": pid, "vinculoNome": "%s — %s" % (pub["numero"], cliente),
                "origem": "robo", "dataFatal": venc.isoformat(),
            }
            banco.set("tarefas", tid, tarefa)
            if cal_svc:
                try:
                    prazo["eventoAgendaId"] = evento_agenda(cal_svc, prazo)
                    prazo["eventoAgendaEmail"] = prazo["responsavelEmail"]
                except Exception as e:  # agenda nunca impede o registro do prazo
                    log("Agenda: falha em %s: %s" % (pid, e))
        banco.set("prazos", pid, prazo)
    return novos, ignorados, resumo


def sincronizar_agenda(banco, cal_svc, log=print):
    """Reflete no Google Agenda as reatribuições e mudanças de data feitas no sistema."""
    n = 0
    for p in banco.todos("prazos"):
        if p.get("origem") != "robo" or not p.get("datafinal") or p.get("cumprido"):
            continue
        if p.get("eventoAgendaId") and (p.get("eventoAgendaEmail", "") != p.get("responsavelEmail", "")
                                        or p.get("eventoAgendaData", p["datafinal"]) != p["datafinal"]):
            try:
                evento_agenda(cal_svc, p, p["eventoAgendaId"])
                banco.set("prazos", p["id"], {"eventoAgendaEmail": p.get("responsavelEmail", ""),
                                              "eventoAgendaData": p["datafinal"]}, merge=True)
                n += 1
            except Exception as e:
                log("Agenda: falha ao sincronizar %s: %s" % (p["id"], e))
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--desde")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json-local", nargs="*")
    ap.add_argument("--saida")
    a = ap.parse_args()

    banco = Banco(dry=a.dry_run)
    cfg = banco.get("config", "feriados") or {}
    cal = Calendario(cfg.get("datas", []))
    desde = date.fromisoformat(a.desde) if a.desde else hoje() - timedelta(days=4)

    pubs, emails = [], 0
    if a.json_local:
        for f in a.json_local:
            d = json.load(open(f))
            emails += 1
            pubs += parse_email(d.get("sender", ""), d.get("htmlBody") or d.get("plaintextBody", ""), d.get("id", ""),
                                d.get("subject", ""), date.fromisoformat(d["date"][:10]) if d.get("date") else hoje())
        cred = None
    else:
        cred = gmail_service()
        # e-mails já processados em execuções anteriores não são baixados de novo; uma carga grande (--desde)
        # avança em etapas: cada execução continua de onde a anterior parou
        cache = (banco.get("config", "emails_lidos") or {}).get("ids", {})
        lidos_agora = {}
        for mid, rem, corpo, assunto, quando in ler_emails(cred, desde, set(cache), lidos_agora):
            emails += 1
            try:
                pubs += parse_email(rem, corpo, mid, assunto, quando)
            except Exception as e:  # um e-mail com formato inesperado não pode travar os demais
                print("Falha ao ler e-mail %s (%s): %s" % (mid, rem, e))
    # DJEN: tudo o que foi disponibilizado para as OABs monitoradas (sempre inclui a 378.037/SP)
    djen_status, djen_qtd = "desativado", 0
    if not a.json_local and os.environ.get("DJEN_ATIVO", "1") == "1":
        oabs = [{"numero": re.sub(r"\D", "", str(o.get("numero", ""))), "uf": str(o.get("uf", "SP")).upper()}
                for o in banco.todos("oabs_monitoradas") if o.get("numero") and o.get("ativo", True) is not False]
        if not any(o["numero"] == OAB_PADRAO["numero"] and o["uf"] == OAB_PADRAO["uf"] for o in oabs):
            oabs.append(dict(OAB_PADRAO))
        djen_pubs, djen_status, falhas = buscar_djen(oabs, desde - timedelta(days=1), hoje())
        djen_qtd = len(djen_pubs)
        pubs += djen_pubs
    pubs = [p for p in pubs if p.get("disponibilizacao") and p["disponibilizacao"] >= desde - timedelta(days=1)]
    # fila do DJEN: publicações que o próprio sistema consultou no navegador (acesso pelo Brasil)
    fila = [] if a.json_local else banco.todos("djen_fila")
    for item in fila:
        try:
            p = djen_para_pub(item)
            if p:
                pubs.append(p)
        except Exception as e:
            print("DJEN (fila): item %s ignorado: %s" % (item.get("id"), e))
    djen_qtd += len(fila)
    if fila:
        djen_status = djen_status if djen_status == "ok" else "ok (pelo sistema)"

    cal_svc = None
    if cred and os.environ.get("AGENDA_ATIVA", "1") == "1" and not a.dry_run:
        from googleapiclient.discovery import build
        cal_svc = build("calendar", "v3", credentials=cred, cache_discovery=False)

    novos, ign, resumo = processar(pubs, banco, cal, cal_svc)
    sinc = sincronizar_agenda(banco, cal_svc) if cal_svc else 0
    for item in fila:  # itens já processados saem da fila
        try:
            banco.delete("djen_fila", str(item["id"]))
        except Exception as e:
            print("DJEN (fila): não foi possível remover %s: %s" % (item.get("id"), e))
    if not a.json_local and not a.dry_run:
        try:
            limite = (hoje() - timedelta(days=45)).isoformat()
            base = (banco.get("config", "emails_lidos") or {}).get("ids", {})
            base.update(lidos_agora)
            banco.set("config", "emails_lidos", {"ids": {k: v for k, v in base.items() if v >= limite}})
        except Exception as e:
            print("Não foi possível atualizar a lista de e-mails lidos: %s" % e)
    exec_id = datetime.now(FUSO).strftime("%Y%m%d-%H%M%S")
    banco.set("robo_execucoes", exec_id, {
        "quando": datetime.now(FUSO).isoformat(timespec="seconds"), "desde": desde.isoformat(),
        "emailsLidos": emails, "publicacoes": len(pubs), "novosPrazos": novos, "jaExistentes": ign,
        "djenStatus": djen_status, "djenPublicacoes": djen_qtd, "emailsPendentes": RITMO.get("pendentes", 0),
        "agendaSincronizados": sinc, "dryRun": a.dry_run})
    print("E-mails lidos: %d | DJEN: %s (%d) | publicações: %d | novos registros: %d | já existentes: %d | agenda sincronizada: %d"
          % (emails, djen_status, djen_qtd, len(pubs), novos, ign, sinc))
    if a.saida:
        json.dump(resumo, open(a.saida, "w"), ensure_ascii=False, indent=1, default=str)


if __name__ == "__main__":
    main()
