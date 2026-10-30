"""Censo da integralidade do texto federal vigente: quem é só retificação/veto e quem é norma curta.

Percorre todas as pastas federais publicadas (sem `_`), lê só as normas vigentes
(`revogada: false`, `null` ou ausente) e classifica cada arquivo:

- `versao_texto` (compilada/original/republicação…);
- artigos próprios pelo reconhecimento da casa (`baixar_federal.artigos_proprios`: «**Art**. 1º»,
  «Art. l97», «Art. único»; linha entre aspas é citação e não conta);
- tamanho em bytes;
- se a epígrafe do corpo traz o número e o ano do título;
- se o corpo é retificação/veto/republicação parcial (`baixar_federal.motivo_texto_parcial`).

Classes: `so_retificacao`, `veto_parcial`, `republicacao_parcial` (o alvo da recuperação);
`sem_artigo_proprio` (sem artigo e sem sinal de errata: revisão manual, não é alvo);
`curta_legitima` (até 2 artigos, sem sinal de errata: lei que dá nome, concede pensão…);
`integral` (o resto).

Saída: scripts/dados/censo-integral-federal-<data>.json (resumo + todo arquivo fora de `integral`)
e .jsonl.gz ao lado com uma linha por arquivo, para auditoria.

    python -I scripts/censo_integral_federal.py [--data 2026-10-30]
"""
import argparse
import collections
import datetime as dt
import gzip
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from baixar_federal import artigos_proprios, motivo_texto_parcial  # noqa: E402

RAIZ = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
FEDERAL = os.path.join(RAIZ, "federal")
ALVO = {"so_retificacao", "veto_parcial", "republicacao_parcial"}


def ler(path, texto=None):
    if texto is None:
        texto = open(path, encoding="utf-8", errors="replace").read()
    if not texto.startswith("---\n") or "\n---\n" not in texto[4:]:
        return None, texto
    cab, corpo = texto[4:].split("\n---\n", 1)
    campos = {}
    for linha in cab.splitlines():
        m = re.fullmatch(r"([\w]+):[ \t]*(.*)", linha)
        if not m:
            continue
        k, v = m.groups()
        try:
            campos[k] = json.loads(v) if v.startswith('"') else v
        except json.JSONDecodeError:
            campos[k] = v
    return campos, corpo


def corpo_sem_titulo(corpo):
    linhas = corpo.lstrip().split("\n", 1)
    if linhas and linhas[0].startswith("# "):
        return linhas[1] if len(linhas) > 1 else ""
    return corpo


def epigrafe_confere(campos, corpo):
    """True/False se o número e o ano do título aparecem nas primeiras linhas; None sem número."""
    numero = str(campos.get("numero") or "").split("-")[0]
    digitos = re.sub(r"\D", "", numero)
    if not digitos:
        return None
    ano = str(campos.get("data") or "")[:4]
    linhas = [l for l in corpo.splitlines() if l.strip()][:4]
    cabeca = re.sub(r"[*_`\\]", "", " ".join(linhas))
    sem_pontos = re.sub(r"(?<=\d)[.\s](?=\d{3}\b)", "", cabeca)
    tem_numero = re.search(r"(?<!\d)0*" + digitos + r"(?!\d)", sem_pontos) is not None
    tem_ano = not ano or ano in sem_pontos or ano[2:] in re.findall(r"\d{2,4}", sem_pontos)
    return bool(tem_numero and tem_ano)


def classificar(corpo):
    art = artigos_proprios(corpo)
    motivo = motivo_texto_parcial(corpo)
    if motivo:
        if "vetadas" in motivo:
            return "veto_parcial", art, motivo
        if "Republicação" in motivo:
            return "republicacao_parcial", art, motivo
        return "so_retificacao", art, motivo
    if art["distintos"] == 0:
        return "sem_artigo_proprio", art, None
    if art["distintos"] <= 2:
        return "curta_legitima", art, None
    return "integral", art, None


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", default=dt.date.today().isoformat())
    ap.add_argument("--antes", action="store_true",
                    help="mede o acervo como era antes da recuperação: usa o texto preservado nos "
                         "federal/_historico_integral_<data>_*.jsonl.gz no lugar do arquivo substituído")
    a = ap.parse_args()
    anteriores = {}
    if a.antes:
        import glob
        for hist in glob.glob(os.path.join(FEDERAL, f"_historico_integral_{a.data.replace('-', '')}_*.jsonl.gz")):
            with gzip.open(hist, "rt", encoding="utf-8") as f:
                for linha in f:
                    r = json.loads(linha)
                    anteriores.setdefault(r["path"], r["md_historico_utf8"])
    linhas, detalhe = [], []
    resumo = collections.defaultdict(collections.Counter)
    por_decada = collections.defaultdict(collections.Counter)
    revogadas = sem_cabecalho = 0
    for pasta in sorted(os.listdir(FEDERAL)):
        if pasta.startswith(("_", ".")) or not os.path.isdir(os.path.join(FEDERAL, pasta)):
            continue
        for raiz, dirs, arquivos in os.walk(os.path.join(FEDERAL, pasta)):
            dirs[:] = sorted(d for d in dirs if not d.startswith(("_", ".")))
            for nome in sorted(arquivos):
                if not nome.endswith(".md"):
                    continue
                path = os.path.join(raiz, nome)
                rel = os.path.relpath(path, RAIZ).replace(os.sep, "/")
                campos, corpo = ler(path, anteriores.get(rel))
                if campos is None:
                    sem_cabecalho += 1
                    continue
                revogada = campos.get("revogada")
                if revogada not in ("false", "null", None, ""):
                    revogadas += 1
                    continue
                corpo = corpo_sem_titulo(corpo)
                classe, art, motivo = classificar(corpo)
                versao = campos.get("versao_texto") or ""
                ano = str(campos.get("data") or "")[:4]
                decada = (ano[:3] + "0") if ano.isdigit() else "sem data"
                reg = {"path": rel, "tipo": pasta, "versao_texto": versao,
                       "revogada": None if revogada in ("null", None, "") else False,
                       "artigos": art["distintos"], "rotulos": art["rotulos"],
                       "bytes": len(anteriores[rel].encode()) if rel in anteriores else os.path.getsize(path), "epigrafe_confere": epigrafe_confere(campos, corpo),
                       "classe": classe}
                if motivo:
                    reg["motivo"] = motivo
                linhas.append(reg)
                resumo[pasta][classe] += 1
                resumo[pasta]["vigentes"] += 1
                if "republica" in versao or "retifica" in versao:
                    resumo[pasta]["versao_republicacao"] += 1
                if classe in ALVO:
                    por_decada[pasta][decada] += 1
                if classe in ALVO or classe == "sem_artigo_proprio":
                    detalhe.append(reg)
    total = collections.Counter()
    for c in resumo.values():
        total.update(c)
    saida = {
        "data": a.data,
        "estado_medido": "antes da recuperação (arquivos substituídos lidos do histórico)" if a.antes else "acervo em disco",
        "criterio": ("Vigentes = revogada false, null ou ausente. Artigos próprios e sinais de errata/veto pelas funções "
                     "de scripts/baixar_federal.py (artigos_proprios, motivo_texto_parcial). Alvo = so_retificacao + "
                     "veto_parcial + republicacao_parcial. curta_legitima e sem_artigo_proprio não são alvo."),
        "arquivos_vigentes": len(linhas), "revogadas_fora": revogadas, "sem_cabecalho": sem_cabecalho,
        "total": dict(total), "por_tipo": {k: dict(v) for k, v in sorted(resumo.items())},
        "alvo_por_tipo_e_decada": {k: dict(sorted(v.items())) for k, v in sorted(por_decada.items())},
        "detalhe": "alvo (so_retificacao, veto_parcial, republicacao_parcial) e sem_artigo_proprio; a lista completa, um arquivo por linha, está no .jsonl.gz ao lado",
        "arquivos": detalhe,
    }
    destino = os.path.join(RAIZ, "scripts", "dados", f"censo-integral-federal-{a.data}.json")
    with open(destino, "w", encoding="utf-8") as f:
        json.dump(saida, f, ensure_ascii=False, indent=1)
        f.write("\n")
    with gzip.open(destino[:-5] + ".jsonl.gz", "wt", encoding="utf-8") as f:
        for reg in linhas:
            f.write(json.dumps(reg, ensure_ascii=False) + "\n")
    print(json.dumps({"vigentes": len(linhas), "total": dict(total)}, ensure_ascii=False))
    print("alvo por tipo:", {k: sum(v[c] for c in ALVO) for k, v in resumo.items() if any(v[c] for c in ALVO)})
    print("gravado", destino)


if __name__ == "__main__":
    sys.exit(main())
