import datetime as dt
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
import baixar_municipal as bm
from baixar_municipal import CALENDARIO_SEM_EDICAO, dia_de_sondagem, inicio_sondado, intervalo_disponivel

SEM_EDICAO = {"error": CALENDARIO_SEM_EDICAO}
EDICAO = {"edicao": [{"link_diario": "publicado_1", "numero_edicao": "1"}], "url_arquivos": "https://x/?i="}


def calendario(primeira_edicao, erro_em=None):
    """Imita o portal: edição em todo dia útil a partir de `primeira_edicao`; nos outros, o "erro"."""
    consultas = []

    def consultar(dia):
        consultas.append(dia)
        if dia == erro_em:
            return {"error": "The read operation timed out"}
        return EDICAO if dia >= primeira_edicao and dia.weekday() < 5 else SEM_EDICAO
    return consultar, consultas


class Sondagem(unittest.TestCase):
    HOJE = dt.date(2026, 12, 11)

    def test_dia_de_sondagem_nunca_cai_em_fim_de_semana(self):
        self.assertEqual(dia_de_sondagem(2026, 11), dt.date(2026, 11, 16))  # 15/11/2026 é domingo
        self.assertEqual(dia_de_sondagem(2026, 12), dt.date(2026, 12, 15))

    def test_select_desde_2009_com_primeira_edicao_em_2012(self):
        # Defeito: o select lista 2009 e o histórico consultava 2009-2011 dia a dia, sem edição.
        consultar, consultas = calendario(dt.date(2012, 6, 12))
        self.assertEqual(inicio_sondado(2009, consultar, self.HOJE), dt.date(2012, 4, 1))
        self.assertEqual(len(consultas), 42)  # um dia por mês, não ~1.100 dias

    def test_folga_nao_volta_antes_do_primeiro_ano(self):
        consultar, _ = calendario(dt.date(2009, 1, 1))
        self.assertEqual(inicio_sondado(2009, consultar, self.HOJE), dt.date(2009, 1, 1))

    def test_falha_de_rede_torna_a_sondagem_inconclusiva(self):
        consultar, _ = calendario(dt.date(2012, 6, 12), erro_em=dt.date(2010, 3, 15))
        self.assertIsNone(inicio_sondado(2009, consultar, self.HOJE))

    def test_sem_edicao_ate_hoje(self):
        consultar, _ = calendario(dt.date(2030, 1, 1))
        self.assertIsNone(inicio_sondado(2026, consultar, self.HOJE))

    def test_intervalo_usa_o_inicio_sondado(self):
        limites = {"primeiro_ano_calendario": 2009, "inicio_sondado": "2012-04-01", "ultima_circulacao": None}
        de, ate = intervalo_disponivel("x", dt.date(2009, 1, 1), self.HOJE, limites)
        self.assertEqual(de, dt.date(2012, 4, 1))
        self.assertEqual(ate, self.HOJE)

    def test_intervalo_sem_sondagem_mantem_o_select(self):
        limites = {"primeiro_ano_calendario": 2009, "ultima_circulacao": None}
        de, _ = intervalo_disponivel("x", dt.date(2008, 1, 1), self.HOJE, limites)
        self.assertEqual(de, dt.date(2009, 1, 1))


class DiaSemEdicao(unittest.TestCase):
    """Defeito: o "erro" de dia sem edição virava falha, ia para _calendario_falhas.jsonl e o dia
    não entrava no cache, sendo consultado de novo a cada execução."""

    def setUp(self):
        self.raiz = tempfile.TemporaryDirectory()
        self.addCleanup(self.raiz.cleanup)
        pagina = '<input name="calendar[_token]" value="tok">'
        opener = mock.MagicMock()
        opener.open.return_value.__enter__.return_value = io.BytesIO(pagina.encode())
        for patcher in (mock.patch.object(bm, "RAIZ", self.raiz.name),
                        mock.patch("urllib.request.build_opener", lambda *a: opener)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.limite = mock.Mock()

    def historico(self, respostas):
        with mock.patch.object(bm, "consultar_calendario", lambda op, url, tok, dia, suf, lim: respostas(dia, suf)):
            return list(bm.edicoes_historicas("assoc", "https://x/assoc/", dt.date(2026, 12, 5),
                                              dt.date(2026, 12, 7), self.limite))

    def test_fim_de_semana_entra_no_cache_sem_falha(self):
        def respostas(dia, sufixo):
            return EDICAO if dia.weekday() < 5 and sufixo == "" else SEM_EDICAO
        edicoes = self.historico(respostas)
        self.assertEqual([data for _, data, _ in edicoes], [dt.date(2026, 12, 7)])
        self.assertFalse(os.path.exists(os.path.join(self.raiz.name, "_calendario_falhas.jsonl")))
        with open(os.path.join(self.raiz.name, "_indice", "assoc", "2026-12-06.json")) as f:
            self.assertEqual(json.load(f), [])  # domingo em cache: não é consultado de novo

    def test_falha_de_rede_continua_registrada(self):
        edicoes = self.historico(lambda dia, sufixo: {"error": "The read operation timed out"})
        self.assertEqual(edicoes, [])
        self.assertTrue(os.path.exists(os.path.join(self.raiz.name, "_calendario_falhas.jsonl")))
        self.assertFalse(os.path.exists(os.path.join(self.raiz.name, "_indice", "assoc", "2026-12-06.json")))


if __name__ == "__main__":
    unittest.main()
