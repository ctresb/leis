"""Evita publicar errata avulsa como se fosse a norma integral."""
from pathlib import Path
import sys
import unittest
import tempfile
import gzip
import json
from unittest.mock import patch, Mock
from urllib.error import HTTPError
sys.path.insert(0, str(Path(__file__).resolve().parent))
import baixar_federal as f


class TextoIntegral(unittest.TestCase):
    def test_recusa_http_nao_e_retentada(self):
        error = HTTPError('https://normas.leg.br/', 403, 'Forbidden', {}, None)
        with patch.object(f, 'LIMITE', Mock()), patch.object(f.urllib.request, 'urlopen', side_effect=error) as request:
            with self.assertRaisesRegex(RuntimeError, 'fonte recusou HTTP 403'):
                f.http_get('https://normas.leg.br/')
        self.assertEqual(request.call_count, 1)

    def test_original_antes_da_retificacao_mais_recente(self):
        original = {'contentUrl': 'https://normas.leg.br/original', 'version': 'Original', 'datePublished': '2000-01-01'}
        errata = {'contentUrl': 'https://normas.leg.br/errata', 'version': 'Intermediate', 'datePublished': '2000-02-01'}
        self.assertEqual(f.escolher_texto({'encoding': [original, errata]}), original)

    def test_compilada_antes_do_original(self):
        original = {'contentUrl': 'https://normas.leg.br/original', 'version': 'Original'}
        atual = {'contentUrl': 'https://normas.leg.br/atual', 'version': 'Current'}
        self.assertEqual(f.escolher_texto({'encoding': [original, atual]}), atual)

    def test_artigo_citado_em_errata_nao_e_artigo_proprio(self):
        corpo = 'DECRETO Nº 3.435, DE 25 DE ABRIL DE 2000.\n\nNos arts. 3º e 5º do Anexo, onde se lê A, leia-se B.'
        self.assertIsNotNone(f.motivo_texto_parcial_decreto('DEC-n', corpo))

    def test_retificacao_com_artigo_copiado_continua_errata(self):
        self.assertIsNotNone(f.motivo_texto_parcial_decreto('DEC-n', '**RETIFICAÇÃO**\n\nArt. 1º Onde se lê A, leia-se B.'))

    def test_artigo_normativo_proprio(self):
        self.assertIsNone(f.motivo_texto_parcial_decreto('DEC-n', 'DECRETO Nº 1\n\n**Art**. 1º Fica aprovado o regulamento.\n\nArt. 2º Revogam-se as disposições.'))

    def test_errata_anexada_depois_da_norma_nao_torna_texto_avulso(self):
        corpo = 'DECRETO Nº 1\n\nArt. 1º Fica aprovado o regulamento.\n\nArt. 2º Este decreto entra em vigor.\n\nBrasília, 1 de janeiro de 2000.\n\nRETIFICAÇÃO\n\nNo anexo, onde se lê A, leia-se B.'
        self.assertIsNone(f.motivo_texto_parcial_decreto('DEC-n', corpo))

    def test_coletor_exige_epigrafe_e_revisao_so_em_area_privada(self):
        d = {'tipo': 'DEC-n', 'numero': '1', 'dataassinatura': '01/01/2000',
             'normaNome': 'Decreto nº 1 de 01/01/2000', 'norma': 'DEC-1-2000-01-01', 'id': 'fixture'}
        html = '<p>DECRETO Nº 1/2000</p><p>Art. 1º Fica autorizado o pagamento.</p><p>Brasília, 1 de janeiro de 2000.</p>'.encode()
        for revision in [False, True]:
            with self.subTest(revisao=revision), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp) / 'federal'
                stage = base / '_fonte/auditorias/revisao/work'
                with patch.object(f, 'RAIZ', str(stage if revision else base)):
                    info = f.montar(d)
                    meta = json.dumps({'legislationIdentifier': info['urn'], 'legislationDate': info['data'],
                                       'legislationType': 'Decreto Numerado',
                                       'encoding': {'contentUrl': 'https://example.invalid/texto', 'version': 'Original'}}).encode()
                    def response(url, *args, **kwargs):
                        return 200, meta if 'api/public/normas?' in url else html
                    with patch.object(f, 'http_get', response):
                        status, _, _ = f.processar(d, revisao_identidade=revision)
                    self.assertEqual(status, 'ok' if revision else 'sem_texto')
                    self.assertEqual(gzip.decompress(Path(info['fonte']).read_bytes()), html)
                    self.assertEqual(Path(info['md']).exists(), revision)
                    if revision:
                        self.assertIn('identidade_pendente_revisao: true', Path(info['md']).read_text())
                with patch.object(f, 'RAIZ', str(base)), patch.object(f, 'http_get', Mock()) as network:
                    with self.assertRaisesRegex(ValueError, 'nunca na raiz publicável'):
                        f.processar(d, revisao_identidade=True)
                    network.assert_not_called()

    def test_coletor_retem_visual_ou_anexo_ausente_preservando_fonte(self):
        d = {'tipo': 'DEC-n', 'numero': '1', 'dataassinatura': '01/01/2000',
             'normaNome': 'Decreto nº 1 de 01/01/2000', 'norma': 'DEC-1-2000-01-01', 'id': 'fixture'}
        base = '<p>DECRETO Nº 1, DE 1 DE JANEIRO DE 2000.</p><p>Art. 1º Fica aprovado o Regimento que com este baixa.</p><p>Brasília, 1 de janeiro de 2000.</p><p>PRESIDENTE</p>'
        for suffix in ['', '<img src="anexo.png">', '<!--[if gte vml 1]><v:imagedata src="a.wmz"/><![endif]-->']:
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as tmp, patch.object(f, 'RAIZ', tmp):
                info = f.montar(d)
                raw = (base + suffix).encode()
                meta = {'encoding': {'contentUrl': 'https://example.invalid/texto', 'version': 'Original'}}
                with patch.object(f, 'obter_metadados', return_value=(info['urn'], meta)), patch.object(f, 'http_get', return_value=(200, raw)):
                    status, _, detail = f.processar(d)
                self.assertEqual(status, 'sem_texto')
                self.assertFalse(Path(info['md']).exists())
                self.assertEqual(gzip.decompress(Path(info['fonte']).read_bytes()), raw)
                self.assertTrue(detail['elementos_visuais'] or detail['evidencia_anexo'])

    def test_visual_fora_tabela_e_em_comentario_condicional(self):
        from preparar_lote_decretos_cache import Visivel
        for html in ['<p>Anexo</p><img src="anexo.png">',
                     '<!--[if gte vml 1]><v:shape><v:imagedata src="anexo.wmz"/></v:shape><![endif]-->',
                     '<p>Fórmula</p><m:oMath>f</m:oMath>']:
            parser = Visivel()
            parser.feed(html)
            self.assertTrue(parser.visual, html)

    def test_promulgacao_de_partes_vetadas_nao_e_a_lei(self):
        # Lei 14.133/2021: o Intermediate (veto parcialmente rejeitado) só traz artigos citados
        corpo = ('**LEI Nº 14.133, DE 1º DE ABRIL DE 2021**\n\nFaço saber que o Congresso Nacional decreta e eu promulgo, '
                 'nos termos do parágrafo 5 o do art. 66 da Constituição Federal, as seguintes partes vetadas da Lei nº 14.133:\n\n'
                 '"**Art. 37** ......\n\n**§ 2º** Ressalvados os casos...\n\n**"Art.** 54 ......\n\nBrasília, 10 de junho de 2021.')
        self.assertEqual(f.artigos_proprios(corpo)['distintos'], 0)
        self.assertIn('vetadas', f.motivo_texto_parcial(corpo))

    def test_lei_inteira_promulgada_apos_veto_total_e_a_norma(self):
        corpo = ('LEI COMPLEMENTAR Nº 152, DE 3 DE DEZEMBRO DE 2015\n\nFaço saber que o Congresso Nacional decreta e eu promulgo, '
                 'nos termos do parágrafo 5º do art. 66 da Constituição, a seguinte Lei Complementar:\n\nArt. 1º Esta Lei dispõe.')
        self.assertIsNone(f.motivo_texto_parcial(corpo))

    def test_retificacao_vale_para_todo_tipo(self):
        corpo = 'Decreto-Lei nº 2.451, de 29 de Julho de 1988\n\nRETIFICAÇÃO\n\nNa página 14.314, LEIA-SE: JOSÉ SARNEY.'
        self.assertIsNotNone(f.motivo_texto_parcial(corpo))
        self.assertIsNone(f.motivo_texto_parcial('LEI Nº 1\n\n**Art**. 1º Concede pensão.\n\nArt. 2º Revogam-se.'))

    def test_republicacao_so_dos_anexos_e_parcial_e_a_integral_nao(self):
        so_anexos = '**REPUBLICAÇÃO**\n\n**LEI Nº 10.694, DE 26 DE JUNHO DE 2003.**\n\n***Abre crédito extraordinário.***\n\n&lt;&lt;ANEXOS>>'
        self.assertIn('Republicação', f.motivo_texto_parcial(so_anexos))
        integral = '**REPUBLICAÇÃO**\n\nLEI Nº 1\n\nArt. 1º Fica aberto o crédito.\n\nArt. 2º Esta Lei entra em vigor.'
        self.assertIsNone(f.motivo_texto_parcial(integral))

    def test_errata_depois_da_lei_completa_e_aceita(self):
        corpo = 'LEI Nº 1\n\nArt. 1º Fica criado.\n\nArt. 2º Esta Lei entra em vigor.\n\nRETIFICAÇÃO\n\nOnde se lê A, leia-se B.'
        self.assertIsNone(f.motivo_texto_parcial(corpo))

    def test_rotulos_de_artigo_do_padrao_da_casa(self):
        corpo = '**Art**. 1º A.\n\nArt. 2.º B.\n\nArtigo 3 C.\n\nArt. l97. D.\n\n"Art. 5º citado."\n\n> Art. 6 E.'
        art = f.artigos_proprios(corpo)
        self.assertEqual(art['distintos'], 5)
        self.assertEqual(f.artigos_proprios('Art. único. Concede.')['distintos'], 1)

    def test_coletor_pula_veto_e_usa_o_original(self):
        d = {'tipo': 'LEI-n', 'numero': '14133', 'dataassinatura': '01/04/2021',
             'normaNome': 'Lei nº 14.133 de 01/04/2021', 'norma': 'LEI-14133-2021-04-01', 'id': 'fixture'}
        veto = '<p>Faço saber que ... promulgo ... as seguintes partes vetadas da Lei nº 14.133:</p><p>"Art. 37 ...</p>'.encode()
        integral = '<p>LEI Nº 14.133, DE 1º DE ABRIL DE 2021</p><p>Art. 1º Esta Lei estabelece normas.</p><p>Art. 2º Esta Lei entra em vigor.</p>'.encode()
        with tempfile.TemporaryDirectory() as tmp, patch.object(f, 'RAIZ', tmp):
            info = f.montar(d)
            meta = {'legislationIdentifier': info['urn'], 'legislationDate': info['data'], 'legislationLegalForce': 'InForce',
                    'encoding': [{'contentUrl': 'https://normas.leg.br/api/binario/veto/texto', 'version': 'Intermediate', 'datePublished': '2021-06-11'},
                                 {'contentUrl': 'https://normas.leg.br/api/binario/orig/texto', 'version': 'Original', 'datePublished': '2021-04-01'}]}
            bruto = json.dumps(meta).encode()
            pedidos = []

            def response(url, *args, **kwargs):
                pedidos.append(url)
                if 'api/public/normas?' in url:
                    return 200, bruto
                return 200, veto if '/veto/' in url else integral
            with patch.object(f, 'http_get', response):
                status, _, _ = f.processar(d)
            self.assertEqual(status, 'ok')
            self.assertTrue(all('/api/public/binario/' in u for u in pedidos if 'binario' in u))
            texto = Path(info['md']).read_text(encoding='utf-8')
            self.assertIn('versao_texto: "original"', texto)
            self.assertIn('Art. 2º', texto)

    def test_coletor_retem_quando_so_ha_veto(self):
        d = {'tipo': 'LEI-n', 'numero': '1', 'dataassinatura': '01/04/2021',
             'normaNome': 'Lei nº 1 de 01/04/2021', 'norma': 'LEI-1-2021-04-01', 'id': 'fixture'}
        veto = '<p>RETIFICAÇÃO</p><p>Onde se lê A, leia-se B.</p>'.encode()
        with tempfile.TemporaryDirectory() as tmp, patch.object(f, 'RAIZ', tmp):
            info = f.montar(d)
            meta = {'encoding': {'contentUrl': 'https://normas.leg.br/api/binario/x/texto', 'version': 'Intermediate'}}
            with patch.object(f, 'obter_metadados', return_value=(info['urn'], meta)), patch.object(f, 'http_get', return_value=(200, veto)):
                status, _, detalhe = f.processar(d)
            self.assertEqual(status, 'sem_texto')
            self.assertIn('retificação', detalhe['motivo'])
            self.assertFalse(Path(info['md']).exists())

    def test_revogacao_de_paragrafo_nao_e_revogacao_da_norma(self):
        import recuperar_integral_federal as r
        self.assertFalse(r.planalto_indica_revogacao('LEI COMPLEMENTAR Nº 214 Art. 1º Fica instituído. § 8º (Revogado pela Lei Complementar nº 227, de 2026)'))
        self.assertTrue(r.planalto_indica_revogacao('LEI Nº 1 (Revogada pela Lei nº 2, de 2000) Art. 1º Fica instituído.'))

    def test_brasao_do_planalto_nao_e_conteudo(self):
        import recuperar_integral_federal as r
        html = '<td><img SRC="../Decreto/Image4.gif" WIDTH="76" HEIGHT="82"><img src="http://x/img/brasao.png"></td><img src="anexo.png" width="300">'
        self.assertEqual(r.sem_brasao(html), '<td></td><img src="anexo.png" width="300">')

    def test_enderecos_planalto_por_tipo_e_epoca(self):
        from baixar_planalto import urls_planalto_norma, BASE
        self.assertEqual(urls_planalto_norma('leis-ordinarias', '14133', '2021-04-01')[0], BASE + '_ato2019-2022/2021/lei/l14133.htm')
        self.assertIn(BASE + 'leis/1989_1994/L8382.htm', urls_planalto_norma('leis-ordinarias', '8382', '1991-12-30'))
        self.assertIn(BASE + 'leis/LEIS_2001/L10171.htm', urls_planalto_norma('leis-ordinarias', '10171', '2001-01-05'))
        self.assertIn(BASE + 'decreto-lei/1937-1946/Del9202.htm', urls_planalto_norma('decretos-lei', '9202', '1946-04-26'))
        self.assertIn(BASE + '_ato2004-2006/2006/Mpv/304.htm', urls_planalto_norma('medidas-provisorias', '304', '2006-06-29'))

    def test_comando_sem_artigos_exige_revisao(self):
        self.assertIsNotNone(f.motivo_texto_parcial_decreto('DEC-n', 'O PRESIDENTE faz públicos os depósitos.\n\nRio de Janeiro.'))


if __name__ == '__main__':
    unittest.main()
