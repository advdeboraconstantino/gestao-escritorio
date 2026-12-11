"""Extração de publicações dos e-mails do Recorte Digital OAB/SP e da AASP."""
import re
import html as _html
import unicodedata
from datetime import date

RX_CNJ = re.compile(r"\b(\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4})\b")
RX_DATA = r"(\d{2}/\d{2}/\d{4})"

ENTES = ("PREFEITURA", "MUNICIPIO", "MUNICÍPIO", "ESTADO DE SAO PAULO", "ESTADO DE SÃO PAULO",
         "FAZENDA", "SPPREV", "SAO PAULO PREVIDENCIA", "SÃO PAULO PREVIDÊNCIA", "IPSM", "IPMJ",
         "INSTITUTO DE PREVIDENCIA", "INSTITUTO DE PREVIDÊNCIA", "IPREM", "JUIZO EX OFFICIO",
         "JUÍZO EX OFFICIO", "UNIAO", "UNIÃO", "INSS", "CAMARA MUNICIPAL", "CÂMARA MUNICIPAL")


def html_para_texto(h: str) -> str:
    h = re.sub(r"(?is)<(script|style).*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</tr>|</div>", "\n", h)
    h = re.sub(r"(?i)</td>|</th>", " | ", h)
    h = re.sub(r"<[^>]+>", " ", h)
    return _html.unescape(h)


def _flat(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def _sem_acento(s: str) -> str:
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()


def _data(s):
    try:
        d, m, a = s.split("/")
        return date(int(a), int(m), int(d))
    except Exception:
        return None


def _cabecalho(texto: str, numero: str):
    """Classe, assunto e nome do cliente a partir do cabeçalho padrão do e-SAJ."""
    classe = assunto = cliente = ""
    t = texto
    m = re.search(r"Recorrente:\s*([^-;]+?)\s*[-;]\s*Recorrid[oa]:\s*([^-;]+?)(?:\s*[-;]|$)", t)
    if not m:
        m = re.search(r"Apelante:\s*([^-;]+?)\s*[-;]\s*Apelad[oa]:\s*([^-;]+?)(?:\s*[-;]|$)", t)
    if not m:
        m = re.search(r"Agravante:\s*([^-;]+?)\s*[-;]\s*Agravad[oa]:\s*([^-;]+?)(?:\s*[-;]|$)", t)
    if m:
        a, b = m.group(1).strip(), m.group(2).strip()
        cliente = b if any(e in _sem_acento(a).upper() for e in map(_sem_acento, ENTES)) else a
    ma = re.search(r"Assunto:\s*([^;]+);", t) or re.search(r";\s*%s;\s*([^;]+);" % re.escape(numero), t)
    if ma:
        assunto = ma.group(1).strip()
    i = t.find(numero)
    if i >= 0:
        resto = t[i + len(numero):]
        resto = re.sub(r"^\s*(/\d+)?\s*(\(processo principal [^)]*\))?\s*", "", resto)
        corte = re.split(r"\s-\s(?:Vistos|VISTOS|Fls\.|Diante|Ante|Trata-se|Manifeste|Recebo|Certid|Considerando|Intime|Vistas|Processo Desarquivado|A materia|A matéria|O pedido|Revogo|Cumpra|Aguarde|Defiro|Concedo|Ciente|Verifica|Em \d|Fl)", resto, maxsplit=1)[0]
        corte = re.sub(r"^[\s-]+", "", corte)
        partes = [p.strip() for p in corte.split(" - ") if p.strip()]
        if partes and partes[0].lower().startswith("processo digital"):
            partes = partes[1:]
        if partes:
            classe = partes[0]
        recursal = bool(re.search(r"Recorrente:|Apelante:|Agravante:", t))
        if len(partes) > 1 and not assunto and not recursal:
            assunto = partes[1]
        if not cliente:
            for p in partes[2:]:
                if p and not any(_sem_acento(e) in _sem_acento(p).upper() for e in ENTES) and len(p) < 90:
                    cliente = p
                    break
    return classe[:120], assunto[:120], cliente[:120]


def parse_oab(texto: str, msg_id: str = ""):
    # Layout novo do Recorte Digital (desde 18/11/2026): "PUBLICAÇÃO 1 / 15"
    if re.search(r"(?i)PUBLICA[ÇC][ÃA]O\s+\d+\s*/\s*\d+", texto):
        return _parse_oab_novo(texto.replace("\xa0", " "), msg_id)
    return _parse_oab_antigo(_flat(texto), msg_id)


def _parse_oab_novo(t: str, msg_id: str = ""):
    blocos = re.split(r"(?i)PUBLICA[ÇC][ÃA]O\s+\d+\s*/\s*\d+", t)
    out = []
    for b in blocos[1:]:
        b = re.split(r"(?i)Total de Publica[çc][õo]es", b)[0]
        md = re.search(r"(?i)Data da Disponibiliza[çc][ãa]o:\s*" + RX_DATA, b)
        mp = re.search(r"(?i)Data da Publica[çc][ãa]o:\s*" + RX_DATA, b)
        mn = re.search(r"(?i)Processo:\s*\|?\s*" + RX_CNJ.pattern, b) or RX_CNJ.search(b)
        if not (md and mn):
            continue
        num = mn.group(1)
        mf = re.search(r"(?i)Fonte:\s*([^\n|]+)", b)
        orgao = ""
        if mf:
            orgao = re.sub(r"^Tribunal de Justi[çc]a de S[ãa]o Paulo\s*-\s*(DJEN\s*-\s*)?", "", mf.group(1).strip())
        # corpo: a partir de "PROCESSO: <número> - CLASSE", descartando essa linha de cabeçalho
        corpo = b
        i = b.find("PROCESSO: " + num)
        if i >= 0:
            corpo = re.sub(r"^PROCESSO:[^\n]*\n", "", b[i:], count=1)
        corpo = re.split(r"POLO ATIVO:|POLO PASSIVO:|Acesso ao documento:", corpo)[0]
        corpo = corpo.replace("|", " ")
        corpo = _flat(corpo)
        classe, assunto, cliente = _cabecalho(corpo, num)
        out.append(dict(fonte="OAB/SP Recorte Digital", emailId=msg_id, numero=num,
                        disponibilizacao=_data(md.group(1)), publicacao=_data(mp.group(1)) if mp else None,
                        orgao=orgao[:160], texto=corpo[:6000], truncado=False,
                        classe=classe, assunto=assunto, cliente=cliente))
    return out


def _parse_oab_antigo(t: str, msg_id: str = ""):
    blocos = re.split(r"\|?\s*Publica[çc][ãa]o:\s*\d+\s*\.\s*\|?", t)
    out = []
    for b in blocos[1:]:
        md = re.search(r"Disponibiliza[çc][ãa]o:\s*" + RX_DATA, b)
        mp = re.search(r"Data de Publica[çc][ãa]o:\s*" + RX_DATA, b)
        mn = re.search(r"PROCESSO:\s*" + RX_CNJ.pattern, b) or RX_CNJ.search(b)
        if not (md and mn):
            continue
        num = mn.group(1)
        mv = re.search(r"Vara:\s*(.+?)\s*\|", b)
        corpo = b.split("||", 1)[1] if "||" in b else b
        corpo = re.split(r"\|\|\|\s*POLO", corpo)[0]
        corpo = re.sub(r"\s*\|\s*Total de Publica[çc][õo]es.*$", "", corpo).strip(" |")
        corpo = re.sub(r"\s*\|\s*$", "", corpo)
        classe, assunto, cliente = _cabecalho(corpo, num)
        out.append(dict(fonte="OAB/SP Recorte Digital", emailId=msg_id, numero=num,
                        disponibilizacao=_data(md.group(1)), publicacao=_data(mp.group(1)) if mp else None,
                        orgao=(mv.group(1).strip() if mv else "")[:160], texto=corpo[:6000], truncado=False,
                        classe=classe, assunto=assunto, cliente=cliente))
    return out


def parse_aasp(texto: str, msg_id: str = ""):
    t = _flat(texto)
    blocos = re.split(r"DJEN[A-Z0-9\-]*\s*Processo n[ºo°]?:\s*", t)
    out = []
    for b in blocos[1:]:
        mn = RX_CNJ.match(b) or RX_CNJ.search(b[:60])
        md = re.search(r"Disponibiliza[çc][ãa]o:\s*" + RX_DATA, b)
        if not (mn and md):
            continue
        num = mn.group(1)
        mo = re.search(r"[ÓO]rg[ãa]o:\s*(.+?)\s*Data de disponibiliza", b)
        corpo = b
        mc = re.search(r"Advogado\(s\)\s*(.*)", b)
        if mc:
            corpo = mc.group(1)
            corpo = re.sub(r"^(?:[A-ZÀ-Ú][A-ZÀ-Ú\s\.'´`-]+ OAB [A-Z]{2}-\d+\s*)+", "", corpo)
        trunc = "CONTINUA" in corpo
        corpo = re.split(r"<b>|\[\.\.\.\]|http://intimacoes", corpo)[0].strip()
        classe, assunto, cliente = _cabecalho(corpo, num)
        out.append(dict(fonte="AASP", emailId=msg_id, numero=num, disponibilizacao=_data(md.group(1)),
                        publicacao=None, orgao=(mo.group(1).strip() if mo else "")[:160], texto=corpo[:6000],
                        truncado=trunc, classe=classe, assunto=assunto, cliente=cliente))
    return out


def parse_email(remetente: str, texto: str, msg_id: str = "", assunto: str = "", data_email=None):
    if "<html" in texto[:2000].lower() or "<table" in texto[:5000].lower() or "<div" in texto[:5000].lower():
        texto = html_para_texto(texto)
    rem = (remetente or "").lower()
    if "recortedigital" in rem:
        return parse_oab(texto, msg_id)
    if "aasp" in rem:
        return parse_aasp(texto, msg_id)
    if "juridiq" in rem:
        return parse_juridiq(texto, msg_id)
    if ".jus.br" in rem:
        # confirmações de protocolo das próprias petições do escritório não geram prazo
        if re.search(r"(?i)protocolo eletr[ôo]nico|peti[çc][ãa]o .{0,40}protocolada|recibo de protocolo", assunto + " " + texto[:600]):
            return []
        if re.search(r"(?i)Num\.\s*Processo:", texto) and re.search(r"(?i)Movimenta[çc][ãa]o:", texto):
            m_t = re.search(r"@([a-z0-9\-]+)\.jus\.br", rem)
            return parse_eproc(texto, msg_id, data_email, "eproc " + (m_t.group(1).upper() if m_t else ""))
        return parse_tribunal(rem, assunto, texto, msg_id, data_email)
    return []


# ------------------------------------------------------------------ Juridiq
def parse_juridiq(texto: str, msg_id: str = ""):
    """E-mails do Juridiq: blocos "Movimentação — <diário>" com Termo, Processo, Publicado em e Conteúdo."""
    t = texto.replace("\xa0", " ")
    partes = re.split(r"(?i)\*?Termo:\*?", t)
    out = []
    for i, b in enumerate(partes[1:], 1):
        diario = [x for x in partes[i - 1].strip().splitlines() if x.strip()]
        diario = re.sub(r"(?i)^.*?Movimenta[çc][ãa]o\s*[—–-]\s*", "", diario[-1]).strip(" |*") if diario else ""
        mn = re.search(r"(?i)Processo:\*?\s*" + RX_CNJ.pattern, b) or RX_CNJ.search(b)
        mp = re.search(r"(?i)Publicado em:\*?\s*" + RX_DATA, b)
        if not (mn and mp):
            continue
        num = mn.group(1)
        corpo = re.split(r"(?i)Conte[úu]do:", b, maxsplit=1)
        corpo = corpo[1] if len(corpo) > 1 else b
        corpo = re.split(r"(?i)Equipe Juridiq|Mensagem autom[áa]tica do Juridiq", corpo)[0]
        md = re.search(r"(?i)Data de disponibiliza[çc][ãa]o:\s*" + RX_DATA, corpo)
        mo = re.search(r"(?i)[ÓO]rg[ãa]o:\s*(.+?)\s+Data de disponibiliza", corpo)
        interno = re.split(r"(?i)\bConte[úu]do:", corpo, maxsplit=1)  # DJN traz um segundo "Conteudo:" com o teor
        teor = interno[1] if len(interno) > 1 else corpo
        teor = re.sub(r"\|?comunicacao_id:\s*\d+\|?", "", teor)
        teor = _flat(teor.replace("|", " "))
        classe, assunto, cliente = _cabecalho(teor, num)
        mpa = re.findall(r"Parte:\s*(.+?)\s+Polo:\s*(?:ATIVO|PASSIVO)", corpo) + \
            re.findall(r"-\s*([^\n()]+?)\s*\(Polo (?:Ativo|Passivo)\)", corpo)
        nossos = [p.strip() for p in mpa if not any(_sem_acento(e) in _sem_acento(p).upper() for e in ENTES)]
        if nossos:  # a lista de partes do Juridiq é mais confiável que o cabeçalho
            cliente = nossos[0]
        pub_data = _data(mp.group(1))
        out.append(dict(fonte="Juridiq", emailId=msg_id, numero=num,
                        disponibilizacao=_data(md.group(1)) if md else pub_data,
                        publicacao=pub_data, orgao=((mo.group(1) if mo else diario) or "")[:160],
                        texto=teor[:6000], truncado=False, classe=classe, assunto=assunto, cliente=cliente[:120]))
    return out


# ------------------------------------------------------------------ eproc TJSP
def parse_eproc(texto: str, msg_id: str = "", data_email=None, fonte="eproc TJSP"):
    """Avisos do eproc: cada bloco "Num. Processo" traz a movimentação e o número do evento."""
    t = _flat(texto.replace("|", " "))
    blocos = re.split(r"(?i)Num\.\s*Processo:", t)
    out = []
    for b in blocos[1:]:
        mn = RX_CNJ.search(b[:80])
        if not mn:
            continue
        num = mn.group(1)
        mm = re.search(r"(?i)Movimenta[çc][ãa]o:\s*(.+?)\s*(?:Evento N[úu]mero:|Partes:|$)", b)
        mev = re.search(r"(?i)Evento N[úu]mero:\s*(\d+)", b)
        mov = (mm.group(1) if mm else "").strip(" -")
        partes = re.split(r"(?i)ATEN[ÇC][ÃA]O:", b)[0]
        # lado do escritório: a advogada aparece logo depois do nome da parte que representa
        lado = "AUTOR"
        ma = re.search(r"(?i)(AUTOR|EXEQUENTE|REQUERENTE|IMPETRANTE|R[ÉE]U|EXECUTADO|REQUERIDO|IMPETRADO)\s+([^*]+?)\s*\*?Advogado\(s\)[^*]*DEBORA", partes)
        if ma:
            lado = _sem_acento(ma.group(1)).upper()
        mc = re.search(r"(?i)(?:AUTOR|EXEQUENTE|REQUERENTE|IMPETRANTE)\s+(.+?)\s*\*?Advogado", partes)
        cliente = mc.group(1).strip() if mc else ""
        teor = "Movimentação no eproc: %s (evento %s). Partes: %s" % (mov, mev.group(1) if mev else "?", _flat(partes)[:400])
        out.append(dict(fonte=fonte.strip(), emailId=msg_id, numero=num, disponibilizacao=data_email,
                        publicacao=data_email, orgao=fonte.strip(), texto=teor, truncado=False,
                        classe="", assunto="", cliente=cliente[:120], movimento=mov,
                        evento=mev.group(1) if mev else "", lado=lado))
    return out


# ------------------------------------------------------------------ Avisos de tribunais (PJe push e outros .jus.br)
def parse_tribunal(remetente: str, assunto: str, texto: str, msg_id: str = "", data_email=None):
    t = _flat(texto.replace("|", " "))
    nums = list(dict.fromkeys(RX_CNJ.findall(assunto + " " + t)))
    if not nums:
        return []
    m_trib = re.search(r"@([a-z0-9\-]+)\.jus\.br", remetente)
    trib = (m_trib.group(1).upper() if m_trib else "Tribunal")
    movs = re.findall(r"(\d{2}/\d{2}/\d{4} \d{2}:\d{2} - [^|]+?)(?=\s+\d{2}/\d{2}/\d{4} \d{2}:\d{2} - |\s+Caso n[ãa]o tenha|$)", t)
    mov = "; ".join(m.strip() for m in movs) or assunto
    out = []
    for num in nums[:10]:
        mp = re.search(r"(?i)Polo Ativo:\s*(.+?)\s+Polo Passivo", t)
        teor = "Aviso do %s (%s): %s. %s" % (trib, assunto.strip(), mov, t[:1200])
        out.append(dict(fonte="Aviso %s" % trib, emailId=msg_id, numero=num, disponibilizacao=data_email,
                        publicacao=data_email, orgao=trib, texto=teor[:6000], truncado=False,
                        classe="", assunto="", cliente=(mp.group(1).strip() if mp else "")[:120],
                        movimento=mov[:500], evento=hashlib_curto(mov), lado="AUTOR"))
    return out


def hashlib_curto(s: str) -> str:
    import hashlib
    return hashlib.sha1((s or "").encode()).hexdigest()[:8]


# ------------------------------------------------------------------ DJEN (API pública do CNJ)
DJEN_URL = "https://comunicaapi.pje.jus.br/api/v1/comunicacao"


def buscar_djen(oabs, inicio: date, fim: date, log=print):
    """Consulta o Diário de Justiça Eletrônico Nacional por OAB. Retorna (publicações, status)."""
    import json
    import time
    import urllib.parse
    import urllib.request
    vistos, out, falhas = set(), [], []
    for oab in oabs:
        pagina = 1
        while pagina <= 30:
            q = urllib.parse.urlencode({"numeroOab": oab["numero"], "ufOab": oab["uf"],
                                        "dataDisponibilizacaoInicio": inicio.isoformat(),
                                        "dataDisponibilizacaoFim": fim.isoformat(),
                                        "itensPorPagina": 100, "pagina": pagina})
            dados = None
            for tentativa in range(4):
                try:
                    req = urllib.request.Request(DJEN_URL + "?" + q, headers={
                        "Accept": "application/json", "User-Agent": "Mozilla/5.0 (robo-prazos escritorio)"})
                    with urllib.request.urlopen(req, timeout=40) as r:
                        dados = json.loads(r.read().decode("utf-8"))
                    break
                except Exception as e:  # 429/instabilidade: espera e tenta de novo
                    erro = e
                    time.sleep(5 * (tentativa + 1))
            if dados is None:
                falhas.append("%s/%s: %s" % (oab["numero"], oab["uf"], erro))
                log("DJEN: falha na OAB %s/%s: %s" % (oab["numero"], oab["uf"], erro))
                break
            itens = dados.get("items") or []
            for it in itens:
                if it.get("id") in vistos or it.get("ativo") is False or it.get("data_cancelamento"):
                    continue
                vistos.add(it.get("id"))
                p = djen_para_pub(it)
                if p:
                    out.append(p)
            if len(itens) < 100:
                break
            pagina += 1
    status = "ok" if not falhas else ("falhou" if len(falhas) == len(oabs) else "parcial")
    return out, status, falhas


def djen_para_pub(it):
    num = it.get("numeroprocessocommascara") or ""
    if not RX_CNJ.fullmatch(num or ""):
        n = re.sub(r"\D", "", it.get("numero_processo") or "")
        if len(n) != 20:
            return None
        num = "%s-%s.%s.%s.%s.%s" % (n[:7], n[7:9], n[9:13], n[13], n[14:16], n[16:])
    try:
        disp = date.fromisoformat((it.get("data_disponibilizacao") or "")[:10])
    except ValueError:
        return None
    texto = _flat(html_para_texto(it.get("texto") or ""))
    dest = [d.get("nome", "") for d in (it.get("destinatarios") or [])]
    nossos = [d for d in dest if d and not any(_sem_acento(e) in _sem_acento(d).upper() for e in ENTES)]
    classe, assunto, cliente = _cabecalho(texto, num)
    return dict(fonte="DJEN", emailId="", djenId=str(it.get("id", "")), numero=num, disponibilizacao=disp,
                publicacao=None, orgao="%s - %s" % (it.get("siglaTribunal", ""), it.get("nomeOrgao", ""))[:160],
                texto=texto[:6000], truncado=False, classe=(it.get("nomeClasse") or classe)[:120],
                assunto=assunto, cliente=(cliente or (nossos[0] if nossos else ""))[:120],
                tipoComunicacao=it.get("tipoComunicacao", ""))
