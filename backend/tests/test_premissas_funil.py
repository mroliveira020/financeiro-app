import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, patch

from models import adotar_premissas_prospeccao, calcular_analise_prospeccao
from premissas_funil import interpretar_premissas


class PremissasFunilTest(unittest.TestCase):
    def setUp(self):
        self.data = datetime(2026, 11, 30, tzinfo=timezone.utc)
        self.sugestao = {
            "id": "revisao-1",
            "schema_versao": 1,
            "avaliacao_publicada_em": self.data,
            "payload": {
                "avaliacao_publicada_em": self.data.isoformat(),
                "cenario_referencia": "otimista",
                "premissas": {
                    "valor_base_operacao": 65000,
                    "tempo_operacao_meses": 12,
                    "comissao_leiloeiro_percentual": 0,
                    "itbi_percentual": 2,
                    "itbi_base_calculo": 128250,
                    "documentacao": 2500,
                    "outros_custos": [{"descricao": "Averbação", "valor": 500}],
                    "iptu_atraso": 1500,
                    "desocupacao": 3000,
                    "manutencao_iptu_mensal": 150,
                    "comissao_corretor_percentual": 6,
                    "condominio_atraso": None,
                },
                "cenarios": [{"nome": "otimista", "valor_estimado_venda": 130000, "reforma": 20000}],
                "resultados_informados": [
                    {"nome": "otimista", "roi_percentual": 26.2, "valor_maximo_lance": 55421}
                ],
            },
        }

    def test_interpreta_exemplo_e_aplica_tolerancia(self):
        cenario, campos, avisos = interpretar_premissas(self.sugestao)
        self.assertEqual(cenario, "otimista")
        self.assertEqual(campos["comissao_leiloeiro_percentual"], 0)
        self.assertIsNone(campos["condominio_atraso"])
        self.assertNotIn("percentual_financiamento", campos)
        self.assertEqual(avisos, [])

        self.sugestao["payload"]["resultados_informados"][0]["valor_maximo_lance"] = 60000
        _, _, avisos = interpretar_premissas(self.sugestao)
        self.assertEqual([aviso["campo"] for aviso in avisos], ["valor_maximo_lance"])

    def test_calculo_da_ficha_inclui_base_de_itbi_e_custos_discriminados(self):
        _, campos, _ = interpretar_premissas(self.sugestao)
        calculada = calcular_analise_prospeccao({**campos, "valor_maximo_lance": 65000})
        self.assertEqual(calculada["itbi_valor"], 2565)
        self.assertEqual(calculada["custo_total_imovel"], 96865)

    @patch("models._upsert_analise_prospeccao")
    @patch("models._ultima_sugestao_premissas")
    @patch("models._bloquear_premissas_manuais")
    @patch("models.conectar")
    def test_adota_somente_valores_apurados_e_preserva_anterior_na_transacao(
        self, conectar, bloquear, ultima, upsert
    ):
        conn, cur = Mock(), Mock()
        conectar.return_value = conn, cur
        bloquear.return_value = {"updated_at": self.data}
        ultima.return_value = self.sugestao
        obter = Mock(return_value={
            "inputs": {"condominio_atraso": 100, "percentual_financiamento": 5, "comissao_leiloeiro_valor": 500},
            "meta": {"updated_at": self.data.isoformat()},
        })
        pedido = {"id": "revisao-1", "versao_manual": self.data.isoformat()}
        adotar_premissas_prospeccao("123", pedido, obter, 2, "Admin")
        self.assertIn("to_jsonb(a)", cur.execute.call_args.args[0])
        calculada = upsert.call_args.args[2]
        self.assertEqual(calculada["condominio_atraso"], 100)
        self.assertEqual(calculada["percentual_financiamento"], 5)
        self.assertEqual(calculada["comissao_leiloeiro_valor"], 0)
        conn.commit.assert_called_once()

        upsert.reset_mock()
        bloquear.return_value = {"updated_at": self.data.replace(day=29)}
        with self.assertRaisesRegex(RuntimeError, "premissas mudaram"):
            adotar_premissas_prospeccao("123", pedido, obter, 2, "Admin")
        upsert.assert_not_called()
