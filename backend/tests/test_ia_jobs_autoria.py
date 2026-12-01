import unittest
from unittest.mock import Mock, patch

from flask import g

from app import app
from models import criar_job_ai_prospeccao


class IaJobsAutoriaTest(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()

    def autenticar(self):
        g.current_user = {"id": 2, "role": "admin", "capabilities": ["admin"]}
        return g.current_user

    @patch("app._sinalizar_mac_mini", return_value=False)
    @patch("app._buscar_contexto_ai_prospeccao", return_value={"created_by": 2})
    @patch("app.criar_job_ai_prospeccao", return_value={"job_id": "job-teste", "status": "pending"})
    def test_rotas_usam_o_usuario_autenticado(self, criar, _contexto, _sinalizar):
        rotas = [
            ("ai-analise/chat", {"mensagem": "__init__", "created_by": 99}, "chat"),
            ("ai-analise/chat", {"mensagem": "Revise as contas", "created_by": 99}, "chat"),
            ("matricula", {"created_by": 99}, "matricula"),
            ("enriquecimento", {"created_by": 99}, "enriquecimento"),
        ]
        with patch("security._ensure_user_loaded", side_effect=self.autenticar):
            for origem in ("capturados", "selecionados"):
                for endpoint, body, tipo in rotas:
                    with self.subTest(origem=origem, endpoint=endpoint):
                        resposta = self.client.post(f"/prospeccoes/{origem}/123/{endpoint}", json=body)
                        self.assertEqual(resposta.status_code, 202)
                        self.assertEqual(criar.call_args.args[1], tipo)
                        self.assertEqual(criar.call_args.kwargs["created_by"], 2)

    @patch("models.conectar")
    def test_insere_autor_e_busca_duplicados_do_mesmo_usuario(self, conectar):
        conn, cursor = Mock(), Mock()
        conectar.return_value = conn, cursor
        cursor.fetchone.side_effect = [None, {
            "id": "um-job", "numero_bem": "123", "tipo": "chat", "status": "pending",
        }]
        resposta = criar_job_ai_prospeccao("123", "chat", {"mensagem": "Revise"}, created_by=2)
        selecao, selecao_args = cursor.execute.call_args_list[2].args
        self.assertIn("created_by = %s", selecao)
        self.assertEqual(selecao_args[2], 2)
        insercao, insercao_args = cursor.execute.call_args_list[3].args
        self.assertIn("created_by", insercao)
        self.assertEqual(insercao_args[-1], 2)
        self.assertEqual(resposta["job_id"], "um-job")
        conn.commit.assert_called_once()
