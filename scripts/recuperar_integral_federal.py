"""Recupera o texto integral das normas federais cujo arquivo é só retificação, veto ou republicação parcial.

Entrada: o censo de `scripts/censo_integral_federal.py` (classes so_retificacao, veto_parcial,
republicacao_parcial). Para cada norma, nesta ordem:

1. normas.leg.br, encoding `Current` (compilado vigente);
2. normas.leg.br, encoding `Original` (publicação no DOU), sempre por /api/public/binario/;
3. Planalto, texto compilado (`baixar_planalto.urls_planalto_norma`), com número e data conferidos
   no próprio texto;
4. sem fonte aceitável: fica pendente, com o motivo — o arquivo antigo não é tocado.

Um candidato só é aceito se não for ele mesmo retificação/veto/republicação parcial
(`baixar_federal.motivo_texto_parcial`), se tiver mais artigos próprios que o arquivo antigo,
se a epígrafe trouxer o número e o ano do título e se não tiver NUL. Decretos passam ainda pelos
gates de identidade, conteúdo visual e anexo próprio do coletor.

O arquivo antigo é preservado integralmente (casa: `_historico_recuperacao_*.jsonl.gz`) em
`federal/_historico_integral_<data>_<tipo>.jsonl.gz`; o .md novo termina com uma nota que aponta
para ele. HTML bruto em `federal/_fonte/` (gzip), como a cadeia faz. Retomável: o estado de cada
norma fica em `federal/_fonte/auditorias/integral-<data>/estado.jsonl`. 401/403/429 param o lote.

    python -I scripts/recuperar_integral_federal.py --caminhos federal/leis-ordinarias/2021/lei-14133-2021-04-01.md --aplicar
    python -I scripts/recuperar_integral_federal.py --tipos leis-ordinarias --aplicar
    python -I scripts/recuperar_integral_federal.py --relatorio     # só regrava o JSON de recuperadas
"""
import argparse
import datetime as dt
import gzip
import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from html import unescape

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import baixar_federal as bf  # noqa: E402
from baixar_planalto import urls_planalto_norma  # noqa: E402
from censo_integral_federal import ALVO, corpo_sem_titulo, epigrafe_confere, ler  # noqa: E402
from comum import decodificar  # noqa: E402
from html2md import convert  # noqa: E402
from identidade_decreto import divergencia_epigrafe_decreto, extrair_epigrafe_decreto  # noqa: E402
from integridade_anexos_decreto import anexo_proprio_ausente  # noqa: E402
from integridade_html_federal import Visivel  # noqa: E402

RAIZ = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
UA = bf.UA
MESES = ["janeiro", "fevereiro", "marco", "abril", "maio", "junho", "julho", "agosto", "setembro",
         "outubro", "novembro", "dezembro"]
VERSAO = {"Current": "compilada (texto vigente)", "Original": "original", "Intermediate": "republicação/retificação"}
DESCRICAO = {"so_retificacao": "uma retificação (errata) publicada depois da norma",
             "veto_parcial": "a promulgação das partes vetadas (veto parcialmente rejeitado)",
             "republicacao_parcial": "uma republicação parcial"}
CAMPOS = ["titulo", "tipo", "numero", "data", "ementa", "revogada", "forca_legal_fonte", "fonte_metadados",
          "sha256_metadados_fonte", "versao_texto", "urn", "fonte", "baixado_em"]


class Recusa(RuntimeError):
    """A fonte recusou acesso (401/403/429): o lote para."""


class Planalto:
    def __init__(self, rps):
        self.limite = bf.Limitador(rps)

    def get(self, url):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html", "Accept-Encoding": "gzip"})
        ultimo = None
        for n in range(3):
            self.limite.esperar()
            try:
                with urllib.request.urlopen(req, timeout=120) as r:
                    dados = r.read()
                    if r.headers.get("Content-Encoding") == "gzip":
                        dados = gzip.decompress(dados)
                    return r.status, dados, r.headers.get("Content-Type") or ""
            except urllib.error.HTTPError as e:
                if e.code in (401, 403, 429):
                    raise Recusa(f"Planalto recusou HTTP {e.code}: {url}") from e
                if e.code in (400, 404, 410):
                    return e.code, b"", ""
                ultimo = e
            except Exception as e:  # rede, timeout
                ultimo = e
            time.sleep(2 * (n + 1) ** 2)
        raise RuntimeError(f"falhou após 3 tentativas: {url}: {ultimo}")


def yaml(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if v is None:
        return "null"
    return json.dumps(v, ensure_ascii=False)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def normal(texto):
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", texto.lower()))


def identidade_no_texto(texto, numero, data):
    """Número e data por extenso na epígrafe: «LEI Nº 14.133, DE 1º DE ABRIL DE 2021»."""
    ano, mes, dia = map(int, data.split("-"))
    base = str(numero).split("-")[0]
    padrao = rf"n?o?{base}de0?{dia}o?de{MESES[mes - 1]}de{ano}"
    return re.search(padrao, normal(texto[:20000])) is not None


def clausula_final(corpo):
    fim = corpo[-4000:]
    return bool(re.search(r"entra(?:rá)?\s+em\s+vigor|vigorar[áa]|vig[êe]ncia|revoga(?:m|-se|das)", fim, re.I))


def avaliar(corpo, campos, artigos_antes, pasta, contar_tachados=False):
    """Gate do candidato; devolve (motivo de recusa ou None, artigos).

    `contar_tachados`: no compilado, artigo revogado continua presente, mas tachado (~~); para
    comparar com a publicação original ele conta.
    """
    if not corpo or not corpo.strip():
        return "corpo vazio", None
    if "\x00" in corpo:
        return "contém NUL", None
    parcial = bf.motivo_texto_parcial(corpo)
    if parcial:
        return parcial, None
    art = bf.artigos_proprios(corpo.replace("~~", "") if contar_tachados else corpo)
    if art["distintos"] <= artigos_antes or art["distintos"] == 0:
        return f"artigos próprios {art['distintos']} não superam os {artigos_antes} do arquivo atual", art
    if epigrafe_confere(campos, corpo) is False:
        return "epígrafe sem o número/ano do título", art
    if pasta == "decretos":
        if not extrair_epigrafe_decreto(corpo):
            return "epígrafe do decreto inconclusiva", art
        div = divergencia_epigrafe_decreto("DEC-n", campos.get("numero", ""), campos.get("data", ""), corpo)
        if div:
            return div["motivo"], art
    return None, art


def sem_brasao(html):
    """Tira o brasão da República do cabeçalho do Planalto: brasao.png, brastra.gif ou o Image4.gif
    das páginas de 2008–2010, sempre com 76 × 82 px. Não é conteúdo da norma."""
    html = re.sub(r"<img\b[^>]*(?:brasao|brastra)[^>]*>", "", html, flags=re.I)
    return re.sub(r"<img\b(?=[^>]*\bwidth=[\"']?76\b)(?=[^>]*\bheight=[\"']?82\b)[^>]*>", "", html, flags=re.I)


def planalto_indica_revogacao(texto):
    r"""«(Revogada pela Lei…)» no cabeçalho, antes do art. 1º, marca a norma inteira como revogada.

    «1(?!\d)» e não «1\b»: em «Art. 1º» o º conta como letra para o \b, o corte não acontecia e
    qualquer «(Revogado pela Lei…)» de um parágrafo passava por revogação da norma.
    """
    cabeca = re.split(r"\bArt(?:igo)?\.?\s*1(?!\d)", texto, maxsplit=1, flags=re.I)[0]
    return re.search(r"Revogad[oa]\s+pel[oa]\s+(?:Decreto|Lei|Medida)", cabeca, re.I) is not None


def gate_visual(pasta, html_texto, corpo):
    if pasta != "decretos":
        return None
    # o brasão do Planalto no topo da página não é conteúdo da norma
    html_texto = sem_brasao(html_texto)
    parsed = Visivel()
    parsed.feed(html_texto)
    ausente = anexo_proprio_ausente(corpo, parsed)
    if parsed.visual:
        return "Conteúdo visual exige validação: " + ",".join(sorted(set(parsed.visual)))[:200]
    if ausente:
        return "Anexo próprio ausente do HTML"
    return None


def metadados(urn):
    url = bf.API_NORMA.format(urllib.parse.quote(urn, safe=":;@!~$-."))
    try:
        st, corpo = bf.http_get(url, "application/json")
    except RuntimeError as e:
        if "fonte recusou" in str(e):
            raise Recusa(str(e)) from e
        raise
    if st != 200 or not corpo.strip():
        return None, None
    meta = json.loads(corpo)
    if meta.get("legislationIdentifier") != urn:
        return None, None
    return meta, bf.registrar_metadados(urn, corpo)


def caminho_fonte(path_md, sufixo=".html.gz"):
    rel = os.path.relpath(path_md, os.path.join(RAIZ, "federal"))
    return os.path.join(RAIZ, "federal", "_fonte", os.path.splitext(rel)[0] + sufixo)


def gravar_bruto(destino, bruto):
    os.makedirs(os.path.dirname(destino), exist_ok=True)
    with gzip.open(destino, "wb") as f:
        f.write(bruto)


def tentar_normas(path, campos, meta, artigos_antes, pasta, tentativas):
    for enc in bf.candidatos_texto(meta):
        versao = enc.get("version")
        if versao not in ("Current", "Original"):
            continue  # Intermediate é justamente o que se está substituindo
        try:
            url, bruto, corpo, motivo = bf.corpo_de_encoding(enc)
        except RuntimeError as e:
            if "fonte recusou" in str(e):
                raise Recusa(str(e)) from e
            tentativas.append({"fonte": "normas.leg.br", "versao": versao, "motivo": "erro: " + str(e)[:200]})
            continue
        except ValueError as e:  # html2md recusa elemento visual dentro de tabela
            tentativas.append({"fonte": "normas.leg.br", "versao": versao, "motivo": "conversão recusada: " + str(e)[:150]})
            continue
        if bruto is None:
            tentativas.append({"fonte": "normas.leg.br", "versao": versao, "url": url, "http": motivo})
            continue
        gravar_bruto(caminho_fonte(path), bruto)
        if motivo:
            tentativas.append({"fonte": "normas.leg.br", "versao": versao, "url": url, "motivo": motivo})
            continue
        recusa, art = avaliar(corpo, campos, artigos_antes, pasta)
        if not recusa and not bruto.startswith(b"%PDF"):
            recusa = gate_visual(pasta, bruto.decode("utf-8", "replace"), corpo)
        if recusa:
            tentativas.append({"fonte": "normas.leg.br", "versao": versao, "url": url, "motivo": recusa,
                               "artigos": art and art["distintos"]})
            continue
        return {"fonte": "normas.leg.br " + versao, "versao_texto": VERSAO[versao], "url_texto": url,
                "url_fonte": "https://normas.leg.br/?urn=" + campos["urn"], "corpo": corpo, "artigos": art,
                "sha256_fonte": sha(bruto), "data_publicacao": enc.get("datePublished")}
    return None


def tentar_planalto(path, campos, artigos_antes, pasta, planalto, tentativas, contar_tachados=False):
    for url in urls_planalto_norma(pasta, campos.get("numero", ""), campos.get("data", "")):
        cache = os.path.join(RAIZ, "federal", "_fonte", "planalto-pendencias", sha(url.encode()) + ".html.gz")
        if os.path.exists(cache):
            bruto, ct = gzip.decompress(open(cache, "rb").read()), ""
        else:
            st, bruto, ct = planalto.get(url)
            if st != 200 or not bruto:
                tentativas.append({"fonte": "Planalto", "url": url, "http": st})
                continue
            gravar_bruto(cache, bruto)
        html = decodificar(bruto, ct)
        html = re.sub(r"<(?:style|script)\b[^>]*>.*?</(?:style|script)>", "", html, flags=re.I | re.S)
        # o brasão da República no cabeçalho da página não é conteúdo da norma
        html = sem_brasao(html)
        texto = unescape(re.sub(r"<[^>]+>", " ", html))
        if not identidade_no_texto(texto, campos.get("numero", ""), campos.get("data", "")):
            tentativas.append({"fonte": "Planalto", "url": url, "motivo": "número/data do título não conferem no texto"})
            continue
        if planalto_indica_revogacao(texto):
            tentativas.append({"fonte": "Planalto", "url": url,
                               "motivo": "Planalto indica revogação; acervo marca vigente — exige revisão"})
            continue
        try:
            corpo = convert(html)
        except ValueError as e:  # html2md recusa elemento visual dentro de tabela
            tentativas.append({"fonte": "Planalto", "url": url, "motivo": "conversão recusada: " + str(e)[:150]})
            continue
        recusa, art = avaliar(corpo, campos, artigos_antes, pasta, contar_tachados)
        if not recusa:
            recusa = gate_visual(pasta, html, corpo)
        if recusa:
            tentativas.append({"fonte": "Planalto", "url": url, "motivo": recusa, "artigos": art and art["distintos"]})
            continue
        gravar_bruto(caminho_fonte(path, ".planalto.html.gz"), bruto)
        return {"fonte": "Planalto compilado", "versao_texto": "compilada (texto vigente)", "url_texto": url,
                "url_fonte": url, "corpo": corpo, "artigos": art, "sha256_fonte": sha(bruto)}
    return None


def montar_md(campos, meta, captura, achado, classe_antes, historico, data_lote):
    forca = bf.como_lista(meta.get("legislationLegalForce")) if meta else []
    revogada_antes = campos.get("revogada")
    revogada = False if forca == ["InForce"] else (False if revogada_antes == "false" else None)
    valores = {
        "titulo": campos["titulo"], "tipo": campos["tipo"], "numero": campos.get("numero", ""),
        "data": campos.get("data", ""), "ementa": campos.get("ementa", ""), "revogada": revogada,
        "forca_legal_fonte": json.dumps(forca, ensure_ascii=False) if meta else None,
        "fonte_metadados": bf.API_NORMA.format(urllib.parse.quote(campos["urn"], safe=":;@!~$-.")) if meta else None,
        "sha256_metadados_fonte": captura["sha256"] if captura else None,
        "versao_texto": achado["versao_texto"], "urn": campos["urn"], "fonte": achado["url_fonte"],
        "baixado_em": data_lote,
    }
    linhas = ["---"]
    for k in CAMPOS:
        v = valores[k]
        if v is None and k in ("forca_legal_fonte", "fonte_metadados", "sha256_metadados_fonte"):
            continue
        linhas.append(f"{k}: {v}" if k in ("data", "baixado_em") else f"{k}: {yaml(v)}")
    linhas += ["---", ""]
    nota = (f"> Nota do acervo ({data_lote}): a transcrição anterior deste arquivo trazia só "
            f"{DESCRICAO[classe_antes]}, sem o corpo da norma. Ela está preservada, byte a byte, em "
            f"`{historico}`.")
    if classe_antes == "veto_parcial" and achado["versao_texto"] == "original":
        nota += (" As partes vetadas promulgadas depois não estão incorporadas a esta publicação original; "
                 "o texto delas está no histórico indicado.")
    corpo = achado["corpo"].rstrip("\n")
    return "\n".join(linhas) + f"# {campos['titulo']}\n\n" + corpo + "\n\n" + nota + "\n"


def processar(reg, planalto, data_lote, aplicar):
    path = os.path.join(RAIZ, reg["path"])
    # bytes como o Git guarda (core.autocrlf no Windows põe CRLF só na cópia de trabalho)
    bruto_antes = open(path, "rb").read().replace(b"\r\n", b"\n")
    campos, corpo_antes = ler(path)
    corpo_antes = corpo_sem_titulo(corpo_antes)
    art_antes = bf.artigos_proprios(corpo_antes)
    classe = reg["classe"]
    if not bf.motivo_texto_parcial(corpo_antes):
        return {"path": reg["path"], "estado": "ignorado", "motivo": "arquivo atual já não é retificação/veto"}
    urn = campos.get("urn")
    tentativas = []
    meta = captura = None
    achado = None
    if urn:
        meta, captura = metadados(urn)
        if meta:
            achado = tentar_normas(path, campos, meta, art_antes["distintos"], reg["tipo"], tentativas)
        else:
            tentativas.append({"fonte": "normas.leg.br", "motivo": "metadados ausentes ou URN divergente"})
    if not achado:
        achado = tentar_planalto(path, campos, art_antes["distintos"], reg["tipo"], planalto, tentativas)
    base = {"path": reg["path"], "classe_antes": classe, "versao_antes": campos.get("versao_texto"),
            "artigos_antes": art_antes["distintos"], "bytes_antes": len(bruto_antes), "sha256_antes": sha(bruto_antes),
            "urn": urn, "tentativas": tentativas}
    if not achado:
        return {**base, "estado": "pendente",
                "motivo": "; ".join(sorted({t.get("motivo") or f"HTTP {t.get('http')}" for t in tentativas})) or "sem fonte"}
    historico = f"federal/_historico_integral_{data_lote.replace('-', '')}_{reg['tipo']}.jsonl.gz"
    novo = montar_md(campos, meta, captura, achado, classe, historico, data_lote).encode("utf-8")
    resultado = {**base, "estado": "recuperada" if aplicar else "candidata", "fonte": achado["fonte"],
                 "versao_texto": achado["versao_texto"], "url_texto": achado["url_texto"], "fonte_md": achado["url_fonte"],
                 "sha256_fonte": achado["sha256_fonte"], "artigos_depois": achado["artigos"]["distintos"],
                 "rotulos_depois": achado["artigos"]["rotulos"],
                 "sequencia_depois": achado["artigos"]["sequencia"], "bytes_depois": len(novo), "sha256_depois": sha(novo),
                 "epigrafe_confere": epigrafe_confere(campos, achado["corpo"]),
                 "clausula_final": clausula_final(achado["corpo"]), "historico": historico}
    if aplicar:
        # primeiro o histórico (fsync), depois a troca atômica do .md
        destino = os.path.join(RAIZ, historico)
        with open(destino, "ab") as f:
            linha = {"path": reg["path"], "sha256_md_anterior": sha(bruto_antes), "sha256_md_novo": sha(novo),
                     "motivo": DESCRICAO[classe], "fonte_nova": achado["url_texto"],
                     "md_historico_utf8": bruto_antes.decode("utf-8")}
            f.write(gzip.compress((json.dumps(linha, ensure_ascii=False) + "\n").encode("utf-8"), mtime=0))
            f.flush()
            os.fsync(f.fileno())
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(novo)
        os.replace(tmp, path)
    return resultado


TIPOS_1B = ("leis-ordinarias", "leis-complementares", "leis-delegadas", "decretos-lei", "medidas-provisorias")


def fase_1b(rec, planalto, data_lote, aplicar):
    """Leis, decretos-lei e MPs recuperados pelo Original: regrava pelo compilado do Planalto.

    Mesmos critérios de aceite, exigindo artigos (tachados incluídos) >= os do Original. Onde o
    Planalto falha, o Original fica e o motivo é anotado. A versão Original vai para o mesmo
    histórico antes da troca.
    """
    path = os.path.join(RAIZ, rec["path"])
    bruto = open(path, "rb").read().replace(b"\r\n", b"\n")
    texto = bruto.decode("utf-8")
    campos, corpo = ler(path, texto)
    corpo = corpo_sem_titulo(corpo)
    corpo = re.split(r"\n> Nota do acervo \(", corpo)[0]
    art_orig = bf.artigos_proprios(corpo)["distintos"]
    tentativas = []
    achado = tentar_planalto(path, campos, art_orig - 1, rec["path"].split("/")[1], planalto, tentativas,
                             contar_tachados=True)
    if not achado:
        motivo = "; ".join(sorted({t.get("motivo") or f"HTTP {t.get('http')}" for t in tentativas})) or "sem endereço Planalto"
        return {**rec, "artigos_original": art_orig, "planalto_1b": "mantido Original", "motivo_planalto_1b": motivo,
                "tentativas_planalto_1b": tentativas}
    cab, _ = texto[4:].split("\n---\n", 1)
    cab = re.sub(r"^versao_texto: .*$", lambda _: "versao_texto: " + yaml(achado["versao_texto"]), cab, flags=re.M)
    cab = re.sub(r"^fonte: .*$", lambda _: "fonte: " + yaml(achado["url_fonte"]), cab, flags=re.M)
    cab = re.sub(r"^baixado_em: .*$", "baixado_em: " + data_lote, cab, flags=re.M)
    historico = rec["historico"]
    tachado = " e as redações alteradas ou revogadas tachadas" if "~~" in achado["corpo"] else ""
    nota = (f"> Nota do acervo ({data_lote}): texto compilado do Planalto, com as alterações posteriores "
            f"embutidas{tachado}. A transcrição anterior deste arquivo trazia só {DESCRICAO[rec['classe_antes']]}, "
            f"sem o corpo da norma; ela e a versão intermediária desta recuperação, pela publicação original no DOU "
            f"(normas.leg.br), estão preservadas, byte a byte, em `{historico}`.")
    novo = ("---\n" + cab + "\n---\n" + f"# {campos['titulo']}\n\n" + achado["corpo"].rstrip("\n")
            + "\n\n" + nota + "\n").encode("utf-8")
    art = achado["artigos"]
    novo_rec = {**rec, "fonte": achado["fonte"], "versao_texto": achado["versao_texto"], "url_texto": achado["url_texto"],
                "fonte_md": achado["url_fonte"], "sha256_fonte": achado["sha256_fonte"],
                "artigos_original": art_orig, "fonte_anterior": "normas.leg.br Original",
                "sha256_original": sha(bruto), "artigos_depois": art["distintos"], "sequencia_depois": art["sequencia"],
                "rotulos_depois": art["rotulos"], "bytes_depois": len(novo), "sha256_depois": sha(novo),
                "epigrafe_confere": epigrafe_confere(campos, achado["corpo"]),
                "clausula_final": clausula_final(achado["corpo"]), "planalto_1b": "regravada"}
    novo_rec.pop("motivo_planalto_1b", None)
    novo_rec.pop("tentativas_planalto_1b", None)
    if aplicar:
        with open(os.path.join(RAIZ, historico), "ab") as f:
            linha = {"path": rec["path"], "sha256_md_anterior": sha(bruto), "sha256_md_novo": sha(novo),
                     "motivo": "versão pela publicação original (normas.leg.br), substituída pelo compilado do Planalto",
                     "fonte_nova": achado["url_texto"], "md_historico_utf8": texto}
            f.write(gzip.compress((json.dumps(linha, ensure_ascii=False) + "\n").encode("utf-8"), mtime=0))
            f.flush()
            os.fsync(f.fileno())
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(novo)
        os.replace(tmp, path)
    return novo_rec


def carregar_estado(path):
    estado = {}
    if os.path.exists(path):
        for linha in open(path, encoding="utf-8"):
            if linha.strip():
                r = json.loads(linha)
                estado[r["path"]] = r
    return estado


def anexo_so_marcador(path):
    """A fonte às vezes traz só o marcador «<<ANEXO II>>» no lugar do anexo: integralidade a rever."""
    try:
        texto = open(os.path.join(RAIZ, path), encoding="utf-8").read()
    except OSError:
        return None
    return bool(re.search(r"(?:&lt;|<)(?:&lt;|<)\s*ANEXOS?\b", texto, re.I))


def relatorio(estado, destino, data_lote, alvos_censo=None):
    # pendente que o censo vigente já não classifica como alvo (critério refinado) sai da conta
    regs = sorted((r for r in estado.values() if r["estado"] == "recuperada" or alvos_censo is None
                   or r["path"] in alvos_censo), key=lambda r: r["path"])
    rec = [r for r in regs if r["estado"] == "recuperada"]
    pend = [r for r in regs if r["estado"] == "pendente"]
    por_fonte, por_tipo = {}, {}
    for r in regs:
        tipo = r["path"].split("/")[1]
        t = por_tipo.setdefault(tipo, {"alvo": 0, "recuperadas": 0, "pendentes": 0})
        t["alvo"] += 1
        if r["estado"] == "recuperada":
            t["recuperadas"] += 1
            por_fonte[r["fonte"]] = por_fonte.get(r["fonte"], 0) + 1
        elif r["estado"] == "pendente":
            t["pendentes"] += 1
    saida = {
        "data": data_lote,
        "criterio": ("Arquivos federais vigentes cujo corpo era só retificação, promulgação de partes vetadas ou "
                     "republicação parcial (scripts/censo_integral_federal.py). Íntegra por normas.leg.br Current, "
                     "Original e Planalto compilado, nesta ordem; aceita só com mais artigos próprios, epígrafe "
                     "conferida e sem sinal de errata (scripts/recuperar_integral_federal.py). Arquivo anterior "
                     "preservado no histórico indicado."),
        "por_tipo": por_tipo, "por_fonte": por_fonte,
        "recuperadas": [{k: r.get(k) for k in ("path", "fonte", "versao_texto", "fonte_md", "url_texto", "artigos_antes",
                                                 "artigos_depois", "sequencia_depois", "bytes_antes", "bytes_depois", "sha256_antes",
                                                 "sha256_depois", "classe_antes", "epigrafe_confere", "clausula_final",
                                                 "historico", "fonte_anterior", "artigos_original", "planalto_1b",
                                                 "motivo_planalto_1b")} | {"anexo_so_marcador": anexo_so_marcador(r["path"])}
                        for r in rec],
        "pendentes": [{k: r.get(k) for k in ("path", "classe_antes", "artigos_antes", "motivo", "tentativas")} for r in pend],
    }
    with open(destino, "w", encoding="utf-8") as f:
        json.dump(saida, f, ensure_ascii=False, indent=1)
        f.write("\n")
    return saida


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", default="2026-10-30")
    ap.add_argument("--censo", default=None)
    ap.add_argument("--tipos", default="")
    ap.add_argument("--caminhos", default="")
    ap.add_argument("--limite", type=int, default=0)
    ap.add_argument("--rps", type=float, default=4)
    ap.add_argument("--rps-planalto", type=float, default=1)
    ap.add_argument("--aplicar", action="store_true")
    ap.add_argument("--refazer-pendentes", action="store_true")
    ap.add_argument("--relatorio", action="store_true")
    ap.add_argument("--fase-1b", action="store_true",
                    help="regrava pelo compilado do Planalto as leis, decretos-lei e MPs recuperadas pelo Original")
    a = ap.parse_args()
    if not 0 < a.rps <= 4 or not 0 < a.rps_planalto <= 4:
        ap.error("rps deve estar entre 0 e 4")
    bf.LIMITE = bf.Limitador(a.rps)
    planalto = Planalto(a.rps_planalto)
    pasta_estado = os.path.join(RAIZ, "federal", "_fonte", "auditorias", "integral-" + a.data.replace("-", ""))
    os.makedirs(pasta_estado, exist_ok=True)
    arq_estado = os.path.join(pasta_estado, "estado.jsonl")
    estado = carregar_estado(arq_estado)
    destino = os.path.join(RAIZ, "scripts", "dados", f"integral-recuperadas-{a.data}.json")
    censo = json.load(open(a.censo or os.path.join(RAIZ, "scripts", "dados", f"censo-integral-federal-{a.data}.json"), encoding="utf-8"))
    alvos_censo = {r["path"] for r in censo["arquivos"] if r["classe"] in ALVO}
    if a.relatorio:
        s = relatorio(estado, destino, a.data, alvos_censo)
        print(json.dumps({"por_tipo": s["por_tipo"], "por_fonte": s["por_fonte"]}, ensure_ascii=False))
        return 0
    if a.fase_1b:
        recs = [r for r in estado.values() if r["estado"] == "recuperada" and r.get("fonte") == "normas.leg.br Original"
                and r["path"].split("/")[1] in TIPOS_1B
                and (a.refazer_pendentes or r.get("planalto_1b") != "mantido Original")]
        if a.caminhos:
            recs = [r for r in recs if r["path"] in set(a.caminhos.split(","))]
        recs.sort(key=lambda r: (r["classe_antes"] != "veto_parcial", r["path"]))
        print(f"{len(recs)} alvos da fase 1b", flush=True)
        cont = {}
        with open(arq_estado, "a", encoding="utf-8") as log:
            for n, rec in enumerate(recs, 1):
                try:
                    r = fase_1b(rec, planalto, a.data, a.aplicar)
                except Recusa as e:
                    print("PARADA: fonte recusou acesso —", e, flush=True)
                    break
                except Exception as e:  # erro de uma norma não derruba o lote; o Original fica
                    r = {**rec, "planalto_1b": "mantido Original",
                         "motivo_planalto_1b": f"erro: {type(e).__name__}: {str(e)[:200]}"}
                if a.aplicar:
                    log.write(json.dumps(r, ensure_ascii=False) + "\n")
                    log.flush()
                    estado[r["path"]] = r
                cont[r["planalto_1b"]] = cont.get(r["planalto_1b"], 0) + 1
                print(f"{n}/{len(recs)} {r['planalto_1b']:16} {r.get('artigos_original')}->{r.get('artigos_depois')} "
                      f"{(r.get('motivo_planalto_1b') or '')[:80]:80} {r['path']}", flush=True)
        print("FIM", cont, flush=True)
        s = relatorio(estado, destino, a.data, alvos_censo)
        print(json.dumps({"por_tipo": s["por_tipo"], "por_fonte": s["por_fonte"]}, ensure_ascii=False))
        return 0
    alvos = [r for r in censo["arquivos"] if r["classe"] in ALVO]
    if a.tipos:
        alvos = [r for r in alvos if r["tipo"] in set(a.tipos.split(","))]
    if a.caminhos:
        alvos = [r for r in alvos if r["path"] in set(a.caminhos.split(","))]
    alvos = [r for r in alvos if r["path"] not in estado
             or (a.refazer_pendentes and estado[r["path"]]["estado"] == "pendente")
             or (a.aplicar and estado[r["path"]]["estado"] == "candidata")]
    if a.limite:
        alvos = alvos[: a.limite]
    print(f"{len(alvos)} alvos", flush=True)
    cont = {}
    with open(arq_estado, "a", encoding="utf-8") as log:
        for n, reg in enumerate(alvos, 1):
            try:
                r = processar(reg, planalto, a.data, a.aplicar)
            except Recusa as e:
                print("PARADA: fonte recusou acesso —", e, flush=True)
                log.write(json.dumps({"path": reg["path"], "estado": "pendente", "motivo": "recusa da fonte: " + str(e)[:200],
                                      "classe_antes": reg["classe"]}, ensure_ascii=False) + "\n")
                break
            except Exception as e:  # erro de uma norma não derruba o lote
                r = {"path": reg["path"], "estado": "pendente", "classe_antes": reg["classe"],
                     "motivo": f"erro: {type(e).__name__}: {str(e)[:200]}"}
            log.write(json.dumps(r, ensure_ascii=False) + "\n")
            log.flush()
            estado[r["path"]] = r
            cont[r["estado"]] = cont.get(r["estado"], 0) + 1
            print(f"{n}/{len(alvos)} {r['estado']:10} {r.get('fonte', r.get('motivo', ''))[:90]:90} {reg['path']}", flush=True)
    print("FIM", cont, flush=True)
    s = relatorio(estado, destino, a.data, alvos_censo)
    print(json.dumps({"por_tipo": s["por_tipo"], "por_fonte": s["por_fonte"]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
