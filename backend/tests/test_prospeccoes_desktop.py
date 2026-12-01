import gzip
import json
import unittest
from unittest.mock import MagicMock, patch
from flask import g
from psycopg2 import OperationalError
from app import app
from db_connection import limites_pool
from models import listar_prospeccoes_capturados, _normalizar_busca_prospeccao, listar_sugestoes_prospeccao


class ProspeccoesDesktopTestCase(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

        def usuario():
            g.current_user = {'id': 1, 'role': 'admin', 'capabilities': ['admin']}
            return g.current_user

        auth = patch('security._ensure_user_loaded', side_effect=usuario)
        auth.start()
        self.addCleanup(auth.stop)

    @patch.dict("os.environ", {"DB_POOL_MIN": "1", "DB_POOL_MAX": "1"})
    def test_pool_do_portal_reserva_uma_conexao_por_thread(self):
        self.assertEqual(limites_pool(True), (2, 2))
        self.assertEqual(limites_pool(False), (1, 1))

    def test_rota_encaminha_filtros_sem_alterar_registros(self):
        with patch('app.listar_prospeccoes_capturados', return_value={'data': [], 'total': 0}) as listar:
            response = self.client.get('/prospeccoes/capturados?busca=Barra&lance_min=80000&lance_max=480000&avaliados=sim&oportunidade=1&page_size=100')
        self.assertEqual(response.status_code, 200)
        args = listar.call_args.kwargs
        self.assertEqual(args['lance_min'], 80000)
        self.assertEqual(args['lance_max'], 480000)
        self.assertEqual(args['busca'], 'Barra')
        self.assertTrue(args['avaliados'])
        self.assertTrue(args['oportunidade'])

    def test_rota_comprime_a_lista_quando_o_cliente_aceita_gzip(self):
        resultado = {"data": [{"numero_bem": "123", "detalhes": "Descrição " * 200}], "total": 1}
        with patch("app.listar_prospeccoes_capturados", return_value=resultado):
            comprimida = self.client.get("/prospeccoes/capturados", headers={"Accept-Encoding": "gzip"})
            normal = self.client.get("/prospeccoes/capturados", headers={"Accept-Encoding": "gzip;q=0"})
        self.assertEqual(comprimida.headers["Content-Encoding"], "gzip")
        self.assertIn("Accept-Encoding", comprimida.headers["Vary"])
        self.assertNotIn("Content-Encoding", normal.headers)
        self.assertEqual(json.loads(gzip.decompress(comprimida.data)), normal.json)
        self.assertLess(len(comprimida.data), len(normal.data))

    def test_rota_rejeita_faixa_invertida_negativa_e_nao_finita(self):
        for query in ['lance_min=200&lance_max=100', 'lance_min=-1', 'lance_max=NaN', 'lance_max=Infinity', 'lance_min=abc', 'avaliados=talvez']:
            with self.subTest(query=query), patch('app.listar_prospeccoes_capturados') as listar:
                self.assertEqual(self.client.get('/prospeccoes/capturados?' + query).status_code, 400)
                listar.assert_not_called()

    @patch("models._garantir_tabela_ai_analise")
    @patch("models.conectar")
    def test_filtros_pagina_e_ausentes_usam_o_mesmo_recorte(self, conectar, _garantir):
        connection, cursor = MagicMock(), MagicMock()
        conectar.return_value = connection, cursor
        cursor.fetchall.return_value = [{"total": 0, "avaliados_ocultos": 2, "numero_bem": None}]
        resultado = listar_prospeccoes_capturados(
            busca="50%_", cidades=["Sto. Antônio", "São Paulo"], lance_min=80000,
            lance_max=480000, avaliados=True, oportunidade=True, order_by="valor",
        )
        query, params = cursor.execute.call_args.args
        self.assertIn("CONCAT_WS(' ', cidade, bairro, numero_bem, tipo_imovel, detalhes)", query)
        self.assertIn("melhor_lance >= %s", query)
        self.assertIn("melhor_lance <= %s", query)
        self.assertIn("avaliado = %s", query)
        self.assertIn("melhor_lance AS chave_ordenacao", query)
        self.assertIn("COUNT(*) FILTER (WHERE presente_ultima_captura IS FALSE)", query)
        self.assertIn("FROM filtrados WHERE presente_ultima_captura IS DISTINCT FROM FALSE", query)
        self.assertIn("%50\\%\\_%", params)
        self.assertIn("santo antonio", params)
        self.assertEqual(params[-2:], [50, 0])
        self.assertEqual(resultado, {"data": [], "total": 0, "avaliados_ocultos": 2})
        connection.commit.assert_not_called()

    @patch("models._garantir_tabela_ai_analise")
    @patch("models.conectar")
    def test_repete_leitura_uma_vez_e_descarta_conexao_interrompida(self, conectar, _garantir):
        interrompida, retomada = MagicMock(), MagicMock()
        primeiro_cursor, segundo_cursor = MagicMock(), MagicMock()
        primeiro_cursor.execute.side_effect = OperationalError("Conexão interrompida")
        segundo_cursor.fetchall.return_value = [{"total": 0, "avaliados_ocultos": 0, "numero_bem": None}]
        conectar.side_effect = [(interrompida, primeiro_cursor), (retomada, segundo_cursor)]
        diagnostico = {}
        resultado = listar_prospeccoes_capturados(diagnostico=diagnostico)
        self.assertEqual(resultado["data"], [])
        self.assertEqual(diagnostico["reconexoes"], 1)
        self.assertEqual(primeiro_cursor.execute.call_args, segundo_cursor.execute.call_args)
        interrompida.close.assert_called_once_with(discard=True)
        retomada.close.assert_called_once_with()
        retomada.commit.assert_not_called()

    def test_normaliza_acentos_e_santo_abreviado(self):
        for texto in ['Santo Antônio', 'Santo Antonio', 'sto Antônio', 'Sto. Antônio', 'STO. ANTONIO']:
            self.assertEqual(_normalizar_busca_prospeccao(texto), 'santo antonio')

    @patch('models._garantir_tabela_ai_analise')
    @patch('models.conectar')
    def test_sugestao_tipo_aplica_o_tipo_exato(self, conectar, _garantir):
        connection, cursor = MagicMock(), MagicMock()
        conectar.return_value = connection, cursor
        cursor.fetchall.return_value = [{'total': 0, 'avaliados_ocultos': 0, 'numero_bem': None}]
        listar_prospeccoes_capturados(busca='Casa', busca_campo='tipo')
        query, params = cursor.execute.call_args_list[0].args
        self.assertIn('lower(tipo_imovel)', query)
        self.assertNotIn("CONCAT_WS(' ', cidade", query)
        self.assertIn('casa', params)

    @patch('models.conectar')
    def test_sugestoes_retornam_categorias_e_respeitam_uf(self, conectar):
        connection, cursor = MagicMock(), MagicMock()
        conectar.return_value = connection, cursor
        cursor.fetchall.return_value = [('cidade', 'Santo Antônio')]
        result = listar_sugestoes_prospeccao('sto antonio', ['GO'])
        self.assertEqual(result, [{'categoria': 'cidade', 'valor': 'Santo Antônio'}])
        query, params = cursor.execute.call_args.args
        self.assertIn('LIMIT 8', query)
        self.assertIn(['GO'], params)
        self.assertIn('%santo antonio%', params)
        connection.close.assert_called_once()
        connection.commit.assert_not_called()
