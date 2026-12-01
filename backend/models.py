from __future__ import annotations

import base64
import hashlib
import os
import secrets
import time
import re
import unicodedata
import uuid
from collections import defaultdict
from functools import lru_cache
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from psycopg2 import InterfaceError, OperationalError
from psycopg2.errors import UniqueViolation
from db_connection import conectar
from config import PROSPECCAO_AVALIACAO_VALIDADE_DIAS
from premissas_funil import interpretar_premissas
import json
from werkzeug.security import generate_password_hash


UPLOAD_DIR = os.path.join(os.path.dirname(__file__), "static", "imoveis")
STATIC_URL_PREFIX = "/static/imoveis"


def _to_float(valor):
    try:
        return float(valor or 0)
    except (TypeError, ValueError):
        return 0.0


def _to_int_or_none(valor):
    if valor in (None, "", "null"):
        return None
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def _normalizar_tipo_movimentacao(valor):
    tipo = (valor or "despesa_imovel").strip().lower()
    if tipo not in {"despesa_imovel", "receita_imovel", "equalizacao_socios"}:
        raise ValueError("Tipo de movimentação inválido")
    return tipo


def _listar_socios_ativos_ids(cur, id_imovel):
    cur.execute(
        """
        SELECT user_id
        FROM imovel_socios
        WHERE id_imovel = %s
          AND COALESCE(ativo, TRUE) = TRUE
          AND percentual_participacao > 0
        ORDER BY user_id
        """,
        (id_imovel,),
    )
    return [row[0] if not isinstance(row, dict) else row["user_id"] for row in cur.fetchall()]


def _resolver_pagador_lancamento(cur, id_imovel, paid_by_user_id, tipo_movimentacao):
    tipo_norm = _normalizar_tipo_movimentacao(tipo_movimentacao)
    paid_by_user_id = _to_int_or_none(paid_by_user_id)
    if tipo_norm != "despesa_imovel":
        return paid_by_user_id

    socios_ids = _listar_socios_ativos_ids(cur, id_imovel)
    if len(socios_ids) <= 1:
        return socios_ids[0] if socios_ids else paid_by_user_id

    if paid_by_user_id is None:
        raise ValueError("Informe quem pagou a despesa para imóveis com múltiplos sócios.")
    if paid_by_user_id not in socios_ids:
        raise ValueError("Quem pagou precisa ser um sócio ativo do imóvel.")
    return paid_by_user_id


def _aliquota_ganho_capital(valor):
    taxa = _to_float(valor)
    if taxa < 0:
        return 0.0
    return taxa if taxa or valor == 0 else 0.15


def _total_estimado(item):
    if not item:
        return 0.0
    orcamento = _to_float(item.get("orcamento"))
    efetivado = _to_float(item.get("valor_efetivado"))
    em_contratacao = _to_float(item.get("valor_em_contratacao"))
    return max(orcamento, efetivado + em_contratacao)


def _metricas_por_imovel(registros, ganho_capital=None):
    if not registros:
        return {
            "valor_efetivado": 0.0,
            "valor_a_investir": 0.0,
            "lucro_projetado": 0.0,
            "ativo_esperado": 0.0,
            "roi_projetado": 0.0,
            "investimento_total": 0.0,
        }

    grupos_base = [r for r in registros if r.get("id_grupo") not in (6, 7, 8, 9)]

    valor_efetivado = sum(_to_float(r.get("valor_efetivado")) for r in grupos_base)
    investimento_total = sum(_total_estimado(r) for r in grupos_base)
    valor_a_investir = sum(_total_estimado(r) - _to_float(r.get("valor_efetivado")) for r in grupos_base)

    def _total_grupo(numero):
        registro = next((r for r in registros if r.get("id_grupo") == numero), None)
        return _total_estimado(registro)

    total_grupo6 = _total_grupo(6)
    total_grupo7 = _total_grupo(7)
    total_grupo8 = _total_grupo(8)
    total_grupo9 = _total_grupo(9)

    custo_do_imovel = investimento_total + total_grupo6
    valor_de_venda = total_grupo8
    corretor = total_grupo7

    ganho_capital_base = valor_de_venda - custo_do_imovel - corretor
    aliquota_ganho_capital = _aliquota_ganho_capital(ganho_capital)
    ir_ganho_capital = max(
        total_grupo9,
        ganho_capital_base * aliquota_ganho_capital if ganho_capital_base > 0 else 0.0,
    )

    lucro_projetado = valor_de_venda - custo_do_imovel - corretor - ir_ganho_capital
    roi_projetado = (lucro_projetado / investimento_total) if investimento_total else 0.0
    ativo_esperado = valor_efetivado + valor_a_investir + lucro_projetado

    return {
        "valor_efetivado": valor_efetivado,
        "valor_a_investir": valor_a_investir,
        "lucro_projetado": lucro_projetado,
        "ativo_esperado": ativo_esperado,
        "roi_projetado": roi_projetado,
        "investimento_total": investimento_total,
    }


@lru_cache(maxsize=1)
def _garantir_coluna_foto():
    conn, cur = conectar()
    try:
        cur.execute("ALTER TABLE imoveis ADD COLUMN IF NOT EXISTS foto_url TEXT")
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        conn.close()


def _remover_foto(caminho_url):
    if not caminho_url:
        return
    nome_arquivo = os.path.basename(caminho_url)
    caminho_arquivo = os.path.join(UPLOAD_DIR, nome_arquivo)
    if os.path.exists(caminho_arquivo):
        try:
            os.remove(caminho_arquivo)
        except OSError:
            pass


def _salvar_foto_base64(imovel_id, data_uri, foto_atual=None):
    if not data_uri or "," not in data_uri:
        return foto_atual

    cabecalho, conteudo = data_uri.split(",", 1)
    if "base64" not in cabecalho:
        return foto_atual

    mime_type = cabecalho.split(";")[0].split(":")[-1].lower()
    extensao = {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/webp": "webp",
    }.get(mime_type, "jpg")

    try:
        dados = base64.b64decode(conteudo)
    except (base64.binascii.Error, ValueError):
        return foto_atual

    os.makedirs(UPLOAD_DIR, exist_ok=True)

    nome_arquivo = f"imovel_{imovel_id}_{uuid.uuid4().hex[:8]}.{extensao}"
    caminho_arquivo = os.path.join(UPLOAD_DIR, nome_arquivo)

    try:
        with open(caminho_arquivo, "wb") as arquivo:
            arquivo.write(dados)
    except OSError:
        return foto_atual

    if foto_atual:
        _remover_foto(foto_atual)

    return f"{STATIC_URL_PREFIX}/{nome_arquivo}"


@lru_cache(maxsize=1)
def _garantir_tabela_usuarios():
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT to_regclass('public.users') AS tabela
            """
        )
        resultado = cur.fetchone()
        if resultado and resultado.get("tabela"):
            cur.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'users'
                  AND column_name IN (
                    'name',
                    'pix_key',
                    'ai_access',
                    'password_reset_required',
                    'invite_token_hash',
                    'invite_expires_at',
                    'invite_created_at'
                  )
                """
            )
            existing = {row[0] for row in cur.fetchall()}
            required = {
                "name",
                "pix_key",
                "ai_access",
                "password_reset_required",
                "invite_token_hash",
                "invite_expires_at",
                "invite_created_at",
            }
            # Em ambientes somente leitura, evita DDL quando a tabela já está no formato esperado.
            if required.issubset(existing):
                return
    finally:
        conn.close()

    conn, cur = conectar()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                name TEXT,
                email TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'prospector',
                pix_key TEXT,
                ai_access BOOLEAN NOT NULL DEFAULT FALSE,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                password_reset_required BOOLEAN NOT NULL DEFAULT FALSE,
                invite_token_hash TEXT,
                invite_expires_at TIMESTAMP WITH TIME ZONE,
                invite_created_at TIMESTAMP WITH TIME ZONE,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS name TEXT
            """
        )
        cur.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS password_reset_required BOOLEAN NOT NULL DEFAULT FALSE
            """
        )
        cur.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS pix_key TEXT
            """
        )
        cur.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS ai_access BOOLEAN NOT NULL DEFAULT FALSE
            """
        )
        cur.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS invite_token_hash TEXT
            """
        )
        cur.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS invite_expires_at TIMESTAMP WITH TIME ZONE
            """
        )
        cur.execute(
            """
            ALTER TABLE users
            ADD COLUMN IF NOT EXISTS invite_created_at TIMESTAMP WITH TIME ZONE
            """
        )
        cur.execute(
            """
            CREATE OR REPLACE FUNCTION set_updated_at()
            RETURNS TRIGGER AS $$
            BEGIN
                NEW.updated_at = NOW();
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql;
            """
        )
        cur.execute(
            """
            DROP TRIGGER IF EXISTS trg_users_updated_at ON users;
            CREATE TRIGGER trg_users_updated_at
            BEFORE UPDATE ON users
            FOR EACH ROW
            EXECUTE FUNCTION set_updated_at();
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def criar_usuario(
    email: str,
    senha: str,
    role: str = "prospector",
    is_active: bool = True,
    nome: str | None = None,
    pix_key: str | None = None,
    ai_access: bool = False,
    capabilities=None,
) -> dict:
    _garantir_tabela_usuarios()
    nome_norm = (nome or "").strip()
    if not nome_norm:
        raise ValueError("Nome obrigatório")
    email_norm = (email or "").strip().lower()
    if not email_norm:
        raise ValueError("E-mail obrigatório")
    role_norm = (role or "prospector").strip().lower()
    capabilities_norm = _normalizar_capacidades_usuario(capabilities, role_norm)
    role_norm = _derivar_role_primario(capabilities_norm, role_norm)
    pix_key_norm = (pix_key or "").strip() or None
    ai_access_bool = bool(ai_access)
    senha_hash = generate_password_hash(senha, method="pbkdf2:sha256", salt_length=16)

    conn, cur = conectar()
    try:
        cur.execute(
            """
            INSERT INTO users (name, email, password_hash, role, pix_key, ai_access, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id, name, email, role, pix_key, ai_access, is_active, created_at, updated_at
            """,
            (nome_norm, email_norm, senha_hash, role_norm, pix_key_norm, ai_access_bool, is_active),
        )
        row = cur.fetchone()
        _sincronizar_capacidades_usuario_cur(cur, row["id"], capabilities_norm, role_norm)
        conn.commit()
        payload = dict(row)
        payload["capabilities"] = capabilities_norm
        return payload
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _hash_invite_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


DEFAULT_SHARED_OWNER_EMAIL = "matheus.mro@gmail.com"
ALLOWED_USER_CAPABILITIES = {"admin", "prospector", "socio", "editor"}


def _capabilities_padrao_do_role(role: str | None) -> list[str]:
    role_norm = (role or "prospector").strip().lower()
    if role_norm == "admin":
        return ["admin", "editor", "prospector", "socio"]
    return ["editor", "prospector"]


def _normalizar_capacidades_usuario(capabilities, role: str | None = None) -> list[str]:
    valores = []
    if isinstance(capabilities, str):
        valores = [capabilities]
    elif isinstance(capabilities, (list, tuple, set)):
        valores = list(capabilities)

    normalizadas = []
    vistos = set()
    for item in valores:
        capability = (item or "").strip().lower()
        if capability not in ALLOWED_USER_CAPABILITIES or capability in vistos:
            continue
        vistos.add(capability)
        normalizadas.append(capability)

    if not normalizadas:
        normalizadas = _capabilities_padrao_do_role(role)

    if "admin" in normalizadas:
        normalizadas = ["admin", "editor", "prospector", "socio"]
    elif "prospector" not in normalizadas and "socio" not in normalizadas:
        normalizadas.append("prospector")

    ordem = ["admin", "prospector", "socio", "editor"]
    return [cap for cap in ordem if cap in normalizadas]


def _derivar_role_primario(capabilities, role_fallback: str | None = None) -> str:
    capabilities_norm = set(_normalizar_capacidades_usuario(capabilities, role_fallback))
    if "admin" in capabilities_norm:
        return "admin"
    return "prospector"


@lru_cache(maxsize=1)
def _garantir_tabela_user_capabilities():
    _garantir_tabela_usuarios()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS user_capabilities (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                capability TEXT NOT NULL,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                PRIMARY KEY (user_id, capability)
            )
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_user_capabilities_user
            ON user_capabilities (user_id)
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_user_capabilities_capability
            ON user_capabilities (capability)
            """
        )
        cur.execute(
            """
            DELETE FROM user_capabilities
            WHERE capability NOT IN ('admin', 'prospector', 'socio', 'editor')
            """
        )
        cur.execute(
            """
            INSERT INTO user_capabilities (user_id, capability)
            SELECT u.id, caps.capability
            FROM users u
            JOIN LATERAL (
                SELECT unnest(
                    CASE
                        WHEN LOWER(COALESCE(u.role, 'prospector')) = 'admin'
                            THEN ARRAY['admin', 'prospector', 'socio', 'editor']
                        ELSE ARRAY['prospector', 'editor']
                    END
                ) AS capability
            ) caps ON TRUE
            WHERE NOT EXISTS (
                SELECT 1
                FROM user_capabilities uc
                WHERE uc.user_id = u.id
            )
            ON CONFLICT (user_id, capability) DO NOTHING
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _listar_capacidades_usuario_cur(cur, user_id: int) -> list[str]:
    _garantir_tabela_user_capabilities()
    cur.execute(
        """
        SELECT capability
        FROM user_capabilities
        WHERE user_id = %s
        ORDER BY capability
        """,
        (user_id,),
    )
    return [row[0] if not isinstance(row, dict) else row["capability"] for row in cur.fetchall()]


def _mapear_capacidades_por_usuario_cur(cur, user_ids) -> dict[int, list[str]]:
    _garantir_tabela_user_capabilities()
    ids = [int(user_id) for user_id in (user_ids or []) if user_id]
    if not ids:
        return {}
    cur.execute(
        """
        SELECT user_id, capability
        FROM user_capabilities
        WHERE user_id = ANY(%s)
        ORDER BY user_id, capability
        """,
        (ids,),
    )
    mapa = {}
    for row in cur.fetchall():
        user_id = row["user_id"] if isinstance(row, dict) else row[0]
        capability = row["capability"] if isinstance(row, dict) else row[1]
        mapa.setdefault(user_id, []).append(capability)
    return mapa


def _sincronizar_capacidades_usuario_cur(cur, user_id: int, capabilities, role: str | None = None) -> list[str]:
    finais = _normalizar_capacidades_usuario(capabilities, role)
    _garantir_tabela_user_capabilities()
    cur.execute("DELETE FROM user_capabilities WHERE user_id = %s", (user_id,))
    if finais:
        cur.executemany(
            """
            INSERT INTO user_capabilities (user_id, capability)
            VALUES (%s, %s)
            """,
            [(user_id, capability) for capability in finais],
        )
    return finais


def obter_capacidades_usuario(user_id: int) -> list[str]:
    if not user_id:
        return []
    _garantir_tabela_user_capabilities()
    conn, cur = conectar()
    try:
        return _listar_capacidades_usuario_cur(cur, user_id)
    finally:
        conn.close()


@lru_cache(maxsize=1)
def _garantir_tabela_imovel_socios():
    _garantir_tabela_usuarios()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS imovel_socios (
                id SERIAL PRIMARY KEY,
                id_imovel INTEGER NOT NULL REFERENCES imoveis(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                percentual_participacao NUMERIC(7,4) NOT NULL DEFAULT 0,
                ativo BOOLEAN NOT NULL DEFAULT TRUE,
                observacao TEXT,
                created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
                UNIQUE (id_imovel, user_id)
            )
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_imovel_socios_imovel
            ON imovel_socios (id_imovel)
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_imovel_socios_user
            ON imovel_socios (user_id)
            """
        )
        cur.execute(
            """
            DROP TRIGGER IF EXISTS trg_imovel_socios_updated_at ON imovel_socios;
            CREATE TRIGGER trg_imovel_socios_updated_at
            BEFORE UPDATE ON imovel_socios
            FOR EACH ROW
            EXECUTE FUNCTION set_updated_at();
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@lru_cache(maxsize=1)
def _garantir_colunas_lancamentos_compartilhado():
    conn, cur = conectar()
    try:
        cur.execute(
            """
            ALTER TABLE lancamentos
            ADD COLUMN IF NOT EXISTS paid_by_user_id INTEGER
            """
        )
        cur.execute(
            """
            ALTER TABLE lancamentos
            ADD COLUMN IF NOT EXISTS beneficiary_user_id INTEGER
            """
        )
        cur.execute(
            """
            ALTER TABLE lancamentos
            ADD COLUMN IF NOT EXISTS tipo_movimentacao TEXT
            """
        )
        cur.execute(
            """
            ALTER TABLE lancamentos
            ADD COLUMN IF NOT EXISTS created_by_user_id INTEGER
            """
        )
        cur.execute(
            """
            ALTER TABLE lancamentos
            ALTER COLUMN tipo_movimentacao SET DEFAULT 'despesa_imovel'
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_lancamentos_paid_by_user_id
            ON lancamentos (paid_by_user_id)
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_lancamentos_beneficiary_user_id
            ON lancamentos (beneficiary_user_id)
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_lancamentos_tipo_movimentacao
            ON lancamentos (tipo_movimentacao)
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _obter_usuario_por_email(email: str):
    if not email:
        return None
    _garantir_tabela_usuarios()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT id, name, email, role, is_active
            FROM users
            WHERE LOWER(email) = LOWER(%s)
            LIMIT 1
            """,
            (email.strip(),),
        )
        row = cur.fetchone()
        if not row:
            return None
        payload = dict(row)
        payload["capabilities"] = _listar_capacidades_usuario_cur(cur, payload["id"])
        return payload
    finally:
        conn.close()


def _validar_usuario_existe(cur, user_id):
    cur.execute("SELECT 1 FROM users WHERE id = %s AND is_active = TRUE", (user_id,))
    return bool(cur.fetchone())


def _validar_imovel_existe(cur, imovel_id):
    cur.execute("SELECT 1 FROM imoveis WHERE id = %s", (imovel_id,))
    return bool(cur.fetchone())


def backfill_imovel_socios_legacy(email_padrao: str = DEFAULT_SHARED_OWNER_EMAIL):
    _garantir_tabela_imovel_socios()
    usuario = _obter_usuario_por_email(email_padrao)
    if not usuario:
        return {"user_found": False, "inserted": 0, "user_id": None}

    conn, cur = conectar()
    try:
        cur.execute(
            """
            INSERT INTO imovel_socios (id_imovel, user_id, percentual_participacao, ativo, observacao)
            SELECT i.id, %s, 100, TRUE, 'Backfill inicial do financeiro compartilhado'
            FROM imoveis i
            WHERE NOT EXISTS (
                SELECT 1
                FROM imovel_socios s
                WHERE s.id_imovel = i.id
                  AND s.ativo = TRUE
            )
            ON CONFLICT (id_imovel, user_id) DO NOTHING
            """,
            (usuario["id"],),
        )
        inserted = cur.rowcount or 0
        conn.commit()
        return {"user_found": True, "inserted": inserted, "user_id": usuario["id"]}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def backfill_lancamentos_paid_by_legacy(email_padrao: str = DEFAULT_SHARED_OWNER_EMAIL):
    _garantir_colunas_lancamentos_compartilhado()
    usuario = _obter_usuario_por_email(email_padrao)
    if not usuario:
        return {"user_found": False, "updated": 0, "user_id": None}

    conn, cur = conectar()
    try:
        cur.execute(
            """
            UPDATE lancamentos
               SET paid_by_user_id = %s
             WHERE paid_by_user_id IS NULL
            """,
            (usuario["id"],),
        )
        updated = cur.rowcount or 0
        conn.commit()
        return {"user_found": True, "updated": updated, "user_id": usuario["id"]}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def listar_socios_imovel(id_imovel, incluir_inativos: bool = False):
    _garantir_tabela_imovel_socios()
    backfill_imovel_socios_legacy()
    conn, cur = conectar()
    try:
        filtros = ["s.id_imovel = %s"]
        params = [id_imovel]
        if not incluir_inativos:
            filtros.append("s.ativo = TRUE")
        cur.execute(
            f"""
            SELECT
                s.id,
                s.id_imovel,
                s.user_id,
                s.percentual_participacao,
                s.ativo,
                s.observacao,
                s.created_at,
                s.updated_at,
                u.name AS user_name,
                u.email AS user_email,
                u.role AS user_role,
                u.pix_key AS user_pix_key
            FROM imovel_socios s
            JOIN users u ON u.id = s.user_id
            WHERE {' AND '.join(filtros)}
            ORDER BY s.ativo DESC, s.percentual_participacao DESC, u.name ASC, u.email ASC
            """,
            tuple(params),
        )
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def listar_imoveis_financeiro_acessiveis(viewer_user_id=None, viewer_role=None):
    _garantir_tabela_imovel_socios()
    backfill_imovel_socios_legacy()

    todos = listar_imoveis()
    if viewer_role == "admin":
        return todos

    if not viewer_user_id:
        return []

    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT DISTINCT id_imovel
            FROM imovel_socios
            WHERE user_id = %s
              AND ativo = TRUE
              AND percentual_participacao > 0
            """,
            (viewer_user_id,),
        )
        permitidos = {
            row["id_imovel"] if isinstance(row, dict) else row[0]
            for row in cur.fetchall()
        }
    finally:
        conn.close()

    return [item for item in todos if item.get("id") in permitidos]


def usuario_participa_imovel(id_imovel, user_id):
    if not user_id:
        return False
    _garantir_tabela_imovel_socios()
    backfill_imovel_socios_legacy()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT 1
            FROM imovel_socios
            WHERE id_imovel = %s
              AND user_id = %s
              AND ativo = TRUE
              AND percentual_participacao > 0
            LIMIT 1
            """,
            (id_imovel, user_id),
        )
        return bool(cur.fetchone())
    finally:
        conn.close()


def salvar_socios_imovel(id_imovel, socios, current_user_id=None):
    _garantir_tabela_imovel_socios()
    backfill_imovel_socios_legacy()

    if not isinstance(socios, list) or not socios:
        raise ValueError("Informe ao menos um sócio")

    normalizados = []
    vistos = set()
    total_ativo = 0.0

    for item in socios:
        if not isinstance(item, dict):
            raise ValueError("Formato de sócio inválido")
        user_id = _to_int_or_none(item.get("user_id"))
        if not user_id:
            raise ValueError("Sócio inválido")
        if user_id in vistos:
            raise ValueError("Sócio duplicado no mesmo imóvel")
        vistos.add(user_id)
        percentual = round(_to_float(item.get("percentual_participacao")), 4)
        if percentual < 0 or percentual > 100:
            raise ValueError("Percentual de participação inválido")
        ativo = percentual > 0
        if ativo:
            total_ativo += percentual
        normalizados.append(
            {
                "user_id": user_id,
                "percentual_participacao": percentual,
                "ativo": ativo,
                "observacao": (item.get("observacao") or "").strip() or None,
            }
        )

    if normalizados and abs(total_ativo - 100.0) > 0.01:
        raise ValueError("A soma das participações ativas deve ser 100%")

    conn, cur = conectar()
    try:
        if not _validar_imovel_existe(cur, id_imovel):
            raise LookupError("Imóvel não encontrado")

        for item in normalizados:
            if not _validar_usuario_existe(cur, item["user_id"]):
                raise ValueError("Sócio não encontrado ou inativo")

        ids_payload = [item["user_id"] for item in normalizados]

        if ids_payload:
            cur.execute(
                """
                UPDATE imovel_socios
                   SET percentual_participacao = 0,
                       ativo = FALSE,
                       observacao = COALESCE(observacao, 'Removido da composição atual')
                 WHERE id_imovel = %s
                   AND user_id <> ALL(%s)
                """,
                (id_imovel, ids_payload),
            )

        for item in normalizados:
            cur.execute(
                """
                INSERT INTO imovel_socios (
                    id_imovel,
                    user_id,
                    percentual_participacao,
                    ativo,
                    observacao
                )
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (id_imovel, user_id)
                DO UPDATE SET
                    percentual_participacao = EXCLUDED.percentual_participacao,
                    ativo = EXCLUDED.ativo,
                    observacao = EXCLUDED.observacao,
                    updated_at = NOW()
                """,
                (
                    id_imovel,
                    item["user_id"],
                    item["percentual_participacao"],
                    item["ativo"],
                    item["observacao"],
                ),
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "id_imovel": id_imovel,
        "socios": listar_socios_imovel(id_imovel, incluir_inativos=True),
        "updated_by_user_id": current_user_id,
    }


def obter_posicao_financeira_compartilhada(id_imovel):
    _garantir_tabela_imovel_socios()
    _garantir_colunas_lancamentos_compartilhado()
    backfill_imovel_socios_legacy()
    backfill_lancamentos_paid_by_legacy()

    socios = listar_socios_imovel(id_imovel)
    if not socios:
        return {
            "id_imovel": id_imovel,
            "socios": [],
            "totais": {
                "total_despesas_operacionais": 0.0,
                "total_equalizacoes": 0.0,
                "total_nao_atribuido": 0.0,
            },
            "equalizacoes": [],
        }

    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT
                id,
                data,
                descricao,
                valor,
                paid_by_user_id,
                beneficiary_user_id,
                equalizacao_operacao_id,
                COALESCE(tipo_movimentacao, 'despesa_imovel') AS tipo_movimentacao,
                id_situacao,
                ativo
            FROM lancamentos
            WHERE id_imovel = %s
              AND id_situacao = 1
              AND (ativo IS DISTINCT FROM FALSE)
            ORDER BY data DESC, id DESC
            """,
            (id_imovel,),
        )
        lancamentos = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()

    return _calcular_posicao_financeira_compartilhada(id_imovel, socios, lancamentos)


def _calcular_posicao_financeira_compartilhada(id_imovel, socios, lancamentos):
    socios_por_id = {}
    for socio in socios:
        user_id = socio["user_id"]
        socios_por_id[user_id] = {
            **socio,
            "total_pago_operacional": 0.0,
            "valor_devido_participacao": 0.0,
            "equalizacao_enviada": 0.0,
            "equalizacao_recebida": 0.0,
            "saldo_liquido": 0.0,
        }

    total_despesas_operacionais = 0.0
    total_equalizacoes = 0.0
    total_nao_atribuido = 0.0
    equalizacoes = []

    unico_socio_id = socios[0]["user_id"] if len(socios) == 1 else None

    for lancamento in lancamentos:
        valor = _to_float(lancamento.get("valor"))
        tipo = lancamento.get("tipo_movimentacao") or "despesa_imovel"
        paid_by_user_id = _to_int_or_none(lancamento.get("paid_by_user_id")) or unico_socio_id
        beneficiary_user_id = _to_int_or_none(lancamento.get("beneficiary_user_id"))

        if tipo == "equalizacao_socios":
            total_equalizacoes += valor
            if paid_by_user_id in socios_por_id:
                socios_por_id[paid_by_user_id]["equalizacao_enviada"] += valor
            if beneficiary_user_id in socios_por_id:
                socios_por_id[beneficiary_user_id]["equalizacao_recebida"] += valor
            equalizacoes.append(
                {
                    "id": lancamento["id"],
                    "data": lancamento["data"],
                    "descricao": lancamento["descricao"],
                    "valor": valor,
                    "paid_by_user_id": paid_by_user_id,
                    "beneficiary_user_id": beneficiary_user_id,
                    "equalizacao_operacao_id": str(lancamento["equalizacao_operacao_id"]) if lancamento.get("equalizacao_operacao_id") else None,
                }
            )
            continue

        if tipo == "receita_imovel":
            continue

        total_despesas_operacionais += valor
        if paid_by_user_id in socios_por_id:
            socios_por_id[paid_by_user_id]["total_pago_operacional"] += valor
        else:
            total_nao_atribuido += valor

    # Ratear centavos pelo maior resto; o desempate usa o ID do sócio.
    # Assim duas participações de 50% sobre um total ímpar não criam dívida fictícia.
    participacoes = {uid: Decimal(str(s['percentual_participacao'])) for uid, s in socios_por_id.items()}
    devidos_centavos = {}
    if sum(participacoes.values()) == 100:
        total_centavos = _centavos_equalizacao(round(total_despesas_operacionais, 2))
        exatos = {uid: Decimal(total_centavos) * percentual / 100 for uid, percentual in participacoes.items()}
        devidos_centavos = {uid: int(v.to_integral_value(rounding=ROUND_FLOOR)) for uid, v in exatos.items()}
        residuo = total_centavos - sum(devidos_centavos.values())
        ordem = sorted(exatos, key=lambda uid: (-(exatos[uid] - devidos_centavos[uid]), uid))
        for uid in ordem[:residuo]:
            devidos_centavos[uid] += 1

    for socio in socios_por_id.values():
        percentual = _to_float(socio.get("percentual_participacao"))
        socio["valor_devido_participacao"] = (
            devidos_centavos[socio['user_id']] / 100 if socio['user_id'] in devidos_centavos
            else round(total_despesas_operacionais * (percentual / 100.0), 2)
        )
        saldo_liquido = round(
            socio["total_pago_operacional"]
            - socio["valor_devido_participacao"]
            + socio["equalizacao_enviada"]
            - socio["equalizacao_recebida"],
            2,
        )
        socio["saldo_liquido"] = 0.0 if abs(saldo_liquido) < 0.005 else saldo_liquido
        socio["total_pago_operacional"] = round(socio["total_pago_operacional"], 2)
        socio["equalizacao_enviada"] = round(socio["equalizacao_enviada"], 2)
        socio["equalizacao_recebida"] = round(socio["equalizacao_recebida"], 2)

    return {
        "id_imovel": id_imovel,
        "socios": list(socios_por_id.values()),
        "totais": {
            "total_despesas_operacionais": round(total_despesas_operacionais, 2),
            "total_equalizacoes": round(total_equalizacoes, 2),
            "total_nao_atribuido": round(total_nao_atribuido, 2),
        },
        "equalizacoes": equalizacoes,
    }


class SaldoEqualizacaoAlterado(ValueError):
    pass


def _centavos_equalizacao(valor):
    try:
        if isinstance(valor, bool):
            raise ValueError
        numero = Decimal(str(valor))
        if not numero.is_finite() or numero != numero.quantize(Decimal('0.01')):
            raise ValueError
        return int(numero * 100)
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise ValueError('Valor monetário inválido; informe até duas casas decimais.') from None


def _contexto_equalizacao_consolidada(cur, id_imovel, usuario_id):
    cur.execute('''SELECT 1 FROM imovel_socios WHERE id_imovel=%s AND user_id=%s
                   AND ativo=TRUE AND percentual_participacao>0''', (id_imovel, usuario_id))
    if not cur.fetchone():
        raise PermissionError('É preciso ser sócio ativo deste imóvel para consultar seus acertos.')
    cur.execute('''
        SELECT s.id_imovel, i.nome AS imovel_nome, s.user_id, s.percentual_participacao,
               u.name AS user_name, u.email AS user_email
        FROM imovel_socios s
        JOIN imoveis i ON i.id=s.id_imovel
        JOIN users u ON u.id=s.user_id
        WHERE s.ativo=TRUE AND s.percentual_participacao>0
          AND EXISTS (SELECT 1 FROM imovel_socios m WHERE m.id_imovel=s.id_imovel
                      AND m.user_id=%s AND m.ativo=TRUE AND m.percentual_participacao>0)
          AND EXISTS (
              SELECT 1 FROM imovel_socios parceiro
              WHERE parceiro.id_imovel=s.id_imovel AND parceiro.user_id<>%s
                AND parceiro.ativo=TRUE AND parceiro.percentual_participacao>0
                AND parceiro.user_id IN (
                    SELECT user_id FROM imovel_socios WHERE id_imovel=%s
                      AND user_id<>%s AND ativo=TRUE AND percentual_participacao>0))
        ORDER BY s.id_imovel,s.user_id
    ''', (usuario_id, usuario_id, id_imovel, usuario_id))
    socios_por_imovel = defaultdict(list)
    for row in cur.fetchall():
        socios_por_imovel[row['id_imovel']].append(dict(row))
    if not socios_por_imovel:
        return {'socios': [], 'avisos': []}
    cur.execute('''
        SELECT id,id_imovel,data,descricao,valor,paid_by_user_id,beneficiary_user_id,
               COALESCE(tipo_movimentacao,'despesa_imovel') AS tipo_movimentacao,
               id_situacao,ativo,equalizacao_operacao_id
        FROM lancamentos WHERE id_imovel=ANY(%s) AND id_situacao=1
          AND ativo IS DISTINCT FROM FALSE ORDER BY id
    ''', (list(socios_por_imovel),))
    lancamentos_por_imovel = defaultdict(list)
    for row in cur.fetchall():
        lancamentos_por_imovel[row['id_imovel']].append(dict(row))
    return _resumir_equalizacoes_consolidadas(
        socios_por_imovel, lancamentos_por_imovel, usuario_id, id_imovel,
    )


def _resumir_equalizacoes_consolidadas(socios_por_imovel, lancamentos_por_imovel, usuario_id, id_imovel):
    grupos = {}
    avisos = []
    for imovel_id, socios in socios_por_imovel.items():
        nome = socios[0]['imovel_nome']
        motivo = None
        if len(socios) != 2:
            motivo = 'O acerto consolidado requer exatamente dois sócios ativos por imóvel.'
        elif sum(Decimal(str(s['percentual_participacao'])) for s in socios) != 100:
            motivo = 'Os percentuais de participação precisam totalizar 100%.'
        lancamentos = lancamentos_por_imovel.get(imovel_id, [])
        posicao = _calcular_posicao_financeira_compartilhada(imovel_id, socios, lancamentos)
        participantes = {s['user_id'] for s in socios}
        sem_pagador = any(
            l.get('tipo_movimentacao') not in {'receita_imovel', 'equalizacao_socios'}
            and l.get('paid_by_user_id') not in participantes for l in lancamentos
        )
        if posicao['totais']['total_nao_atribuido'] != 0 or sem_pagador:
            motivo = 'Existem despesas sem pagador atribuído a um sócio ativo.'
        if sum(_centavos_equalizacao(s['saldo_liquido']) for s in posicao['socios']) != 0:
            motivo = 'Os saldos dos sócios não fecham; revise os lançamentos e percentuais.'
        if motivo:
            avisos.append({'id_imovel': imovel_id, 'nome': nome, 'motivo': motivo})
            continue
        saldo = next(s['saldo_liquido'] for s in posicao['socios'] if s['user_id'] == usuario_id)
        centavos = _centavos_equalizacao(saldo)
        if centavos == 0:
            continue
        parceiro = next(s for s in socios if s['user_id'] != usuario_id)
        grupo = grupos.setdefault(parceiro['user_id'], {
            'socio_id': parceiro['user_id'], 'socio_nome': parceiro['user_name'] or parceiro['user_email'],
            'imoveis': [],
        })
        versao = hashlib.sha256(json.dumps(
            {'socios': socios, 'lancamentos': lancamentos}, sort_keys=True, default=str,
        ).encode()).hexdigest()
        grupo['imoveis'].append({
            'id_imovel': imovel_id, 'nome': nome, 'atual': imovel_id == id_imovel,
            'saldo_centavos': centavos, 'versao': versao,
        })
    for grupo in grupos.values():
        grupo['saldo_centavos'] = sum(i['saldo_centavos'] for i in grupo['imoveis'])
    return {'socios': list(grupos.values()), 'avisos': avisos}


def obter_equalizacoes_consolidadas(id_imovel, usuario_id):
    conn, cur = conectar()
    try:
        return _contexto_equalizacao_consolidada(cur, id_imovel, usuario_id)
    finally:
        conn.close()


def _preparar_pedido_equalizacao(payload, usuario_id, id_imovel):
    if not isinstance(payload, dict):
        raise ValueError('Informe os dados do acerto consolidado.')
    try:
        operacao_id = str(uuid.UUID(str(payload.get('operacao_id'))))
        socio_id = int(payload.get('socio_id'))
        data_operacao = date.fromisoformat(payload.get('data', ''))
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Informe uma identificação, um sócio e uma data válidos.') from None
    if socio_id <= 0 or socio_id == usuario_id:
        raise ValueError('Selecione outro sócio para o acerto.')
    itens = payload.get('imoveis')
    if not isinstance(itens, list) or not 2 <= len(itens) <= 100:
        raise ValueError('Selecione entre dois e cem imóveis para consolidar.')
    selecionados = []
    for item in itens:
        if not isinstance(item, dict) or type(item.get('id_imovel')) is not int or item['id_imovel'] <= 0:
            raise ValueError('A seleção de imóveis é inválida.')
        versao = item.get('versao')
        if not isinstance(versao, str) or len(versao) != 64:
            raise ValueError('Atualize os saldos antes de confirmar o acerto.')
        selecionados.append({'id_imovel': item['id_imovel'], 'versao': versao})
    selecionados.sort(key=lambda i: i['id_imovel'])
    if len({i['id_imovel'] for i in selecionados}) != len(selecionados):
        raise ValueError('Um imóvel não pode aparecer duas vezes no mesmo acerto.')
    descricao = payload.get('descricao') or ''
    if not isinstance(descricao, str) or len(descricao) > 500:
        raise ValueError('A observação deve ter até 500 caracteres.')
    pedido = {'usuario_id': usuario_id, 'socio_id': socio_id, 'origem_imovel_id': id_imovel,
              'data': data_operacao.isoformat(), 'descricao': descricao.strip(), 'imoveis': selecionados}
    pedido_hash = hashlib.sha256(json.dumps(pedido, sort_keys=True).encode()).hexdigest()
    return operacao_id, pedido, pedido_hash


def _resposta_equalizacao_operacao(row, repetida=False):
    return {'operacao_id': str(row['id']), 'valor_transferido': float(row['valor_transferido']),
            'paid_by_user_id': row['paid_by_user_id'], 'beneficiary_user_id': row['beneficiary_user_id'],
            'imoveis': row['itens'], 'repetida': repetida}


def registrar_equalizacao_consolidada(id_imovel, usuario_id, payload):
    operacao_id, pedido, pedido_hash = _preparar_pedido_equalizacao(payload, usuario_id, id_imovel)

    def gravar(cur):
        cur.execute("SET LOCAL lock_timeout = '5s'")
        # Uma repetição simultânea do mesmo pedido aguarda a primeira operação.
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ('equalizacao:' + operacao_id,))
        cur.execute('SELECT * FROM equalizacao_operacoes WHERE id=%s', (operacao_id,))
        anterior = cur.fetchone()
        if anterior:
            if anterior['usuario_id'] != usuario_id:
                raise PermissionError('Este acerto pertence a outro usuário.')
            if anterior['pedido_hash'] != pedido_hash:
                raise ValueError('A identificação do acerto já foi usada com outros dados.')
            return _resposta_equalizacao_operacao(anterior, repetida=True)
        # Os triggers dos lançamentos e participações usam o mesmo bloqueio.
        ids_bloqueados = sorted({id_imovel, *(i['id_imovel'] for i in pedido['imoveis'])})
        for imovel_id in ids_bloqueados:
            cur.execute('SELECT bloquear_financeiro_imovel(%s)', (imovel_id,))
        contexto = _contexto_equalizacao_consolidada(cur, id_imovel, usuario_id)
        grupo = next((g for g in contexto['socios'] if g['socio_id'] == pedido['socio_id']), None)
        disponiveis = {i['id_imovel']: i for i in grupo['imoveis']} if grupo else {}
        parcelas = []
        for item in pedido['imoveis']:
            atual = disponiveis.get(item['id_imovel'])
            if not atual:
                raise SaldoEqualizacaoAlterado('Um imóvel deixou de estar disponível para este acerto. Atualize os saldos.')
            if atual['versao'] != item['versao']:
                raise SaldoEqualizacaoAlterado('Os saldos mudaram desde a consulta. Atualize e confira o acerto novamente.')
            parcelas.append({'id_imovel': item['id_imovel'], 'saldo_centavos': atual['saldo_centavos']})
        saldo = sum(p['saldo_centavos'] for p in parcelas)
        pagador = pedido['socio_id'] if saldo > 0 else usuario_id if saldo < 0 else None
        recebedor = usuario_id if saldo > 0 else pedido['socio_id'] if saldo < 0 else None
        cur.execute('''INSERT INTO equalizacao_operacoes
            (id,usuario_id,socio_id,origem_imovel_id,data,descricao,valor_transferido,
             paid_by_user_id,beneficiary_user_id,itens,pedido_hash)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s) RETURNING *''',
            (operacao_id, usuario_id, pedido['socio_id'], id_imovel, pedido['data'], pedido['descricao'],
             Decimal(abs(saldo)) / 100, pagador, recebedor, json.dumps(parcelas), pedido_hash))
        operacao = dict(cur.fetchone())
        for parcela in parcelas:
            saldo_imovel = parcela['saldo_centavos']
            paga = pedido['socio_id'] if saldo_imovel > 0 else usuario_id
            recebe = usuario_id if saldo_imovel > 0 else pedido['socio_id']
            cur.execute('''INSERT INTO lancamentos
                (data,id_imovel,id_categoria,id_situacao,descricao,valor,ativo,
                 paid_by_user_id,beneficiary_user_id,tipo_movimentacao,created_by_user_id,equalizacao_operacao_id)
                VALUES (%s,%s,0,1,%s,%s,TRUE,%s,%s,'equalizacao_socios',%s,%s)''',
                (pedido['data'], parcela['id_imovel'], 'Rateio de acerto consolidado ' + operacao_id[:8]
                 + (': ' + pedido['descricao'] if pedido['descricao'] else ''),
                 Decimal(abs(saldo_imovel)) / 100, paga, recebe, usuario_id, operacao_id))
        return _resposta_equalizacao_operacao(operacao)

    return _executar_gravacao_lancamentos(gravar)


@lru_cache(maxsize=1)
def _garantir_colunas_prospeccao_autoria():
    conn, cur = conectar()
    try:
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados
            ADD COLUMN IF NOT EXISTS created_by INTEGER
            """
        )
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados
            ADD COLUMN IF NOT EXISTS created_by_name TEXT
            """
        )
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados
            ADD COLUMN IF NOT EXISTS ativo BOOLEAN NOT NULL DEFAULT TRUE
            """
        )
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados
            ADD COLUMN IF NOT EXISTS inativado_em TIMESTAMPTZ NULL
            """
        )
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados
            ADD COLUMN IF NOT EXISTS inativado_por INTEGER NULL
            """
        )
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados
            ADD COLUMN IF NOT EXISTS inativado_por_name TEXT NULL
            """
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _garantir_tabela_prospeccao_observacoes():
    conn, cur = conectar()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS imoveis_selecionados_observacoes (
                id BIGSERIAL PRIMARY KEY,
                numero_bem TEXT NOT NULL,
                observacao TEXT NOT NULL,
                created_by INTEGER NULL,
                created_by_name TEXT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_imoveis_sel_obs_numero_bem_created_at
            ON imoveis_selecionados_observacoes (numero_bem, created_at DESC)
            """
        )
        cur.execute(
            """
            INSERT INTO imoveis_selecionados_observacoes (
                numero_bem, observacao, created_by, created_by_name, created_at
            )
            SELECT
                s.numero_bem,
                s.observacoes,
                s.created_by,
                s.created_by_name,
                COALESCE(s.updated_at, s.created_at, now())
            FROM imoveis_selecionados s
            WHERE s.observacoes IS NOT NULL
              AND BTRIM(s.observacoes) <> ''
              AND NOT EXISTS (
                  SELECT 1
                  FROM imoveis_selecionados_observacoes o
                  WHERE o.numero_bem = s.numero_bem
              )
            """
        )
        conn.commit()
    finally:
        conn.close()


@lru_cache(maxsize=1)
def _garantir_tabela_prospeccao_analise():
    conn, cur = conectar()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS imoveis_selecionados_analise (
                numero_bem TEXT PRIMARY KEY REFERENCES imoveis_selecionados(numero_bem),
                link_google_maps TEXT NULL,
                valor_base_operacao NUMERIC NULL,
                tempo_operacao_meses INTEGER NOT NULL DEFAULT 12,
                valor_maximo_lance NUMERIC NULL,
                percentual_financiamento NUMERIC NULL,
                prestacao_mensal_financiamento NUMERIC NULL,
                valor_estimado_venda NUMERIC NULL,
                reforma NUMERIC NULL,
                condominio_atraso NUMERIC NULL,
                iptu_atraso NUMERIC NULL,
                desocupacao NUMERIC NULL,
                itbi_percentual NUMERIC NULL,
                itbi_valor NUMERIC NULL,
                documentacao NUMERIC NULL,
                manutencao_agua_mensal NUMERIC NULL,
                manutencao_luz_mensal NUMERIC NULL,
                manutencao_condominio_mensal NUMERIC NULL,
                manutencao_iptu_mensal NUMERIC NULL,
                comissao_leiloeiro_percentual NUMERIC NULL,
                comissao_leiloeiro_valor NUMERIC NULL,
                comissao_corretor_percentual NUMERIC NULL,
                comissao_corretor_valor NUMERIC NULL,
                ganho_capital_percentual NUMERIC NULL,
                ganho_capital_valor NUMERIC NULL,
                created_by INTEGER NULL,
                created_by_name TEXT NULL,
                updated_by INTEGER NULL,
                updated_by_name TEXT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados_analise
            ADD COLUMN IF NOT EXISTS prestacao_mensal_financiamento NUMERIC NULL
            """
        )
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados_analise
            DROP CONSTRAINT IF EXISTS imoveis_selecionados_analise_numero_bem_fkey
            """
        )
        conn.commit()
    finally:
        conn.close()


@lru_cache(maxsize=1)
def verificar_schema_lista_prospeccao():
    conn, cur = conectar(autocommit=True)
    try:
        cur.execute("""
            SELECT to_regclass('public.imoveis_selecionados_ai_analise') IS NOT NULL
               AND NOT EXISTS (
                   SELECT 1 FROM pg_constraint
                   WHERE conrelid = to_regclass('public.imoveis_selecionados_ai_analise')
                     AND conname = 'imoveis_selecionados_ai_analise_numero_bem_fkey'
               ) AS pronto
        """)
        return cur.fetchone()["pronto"]
    finally:
        conn.close()


@lru_cache(maxsize=1)
def _garantir_tabela_ai_analise():
    if verificar_schema_lista_prospeccao():
        return
    conn, cur = conectar()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS imoveis_selecionados_ai_analise (
                numero_bem TEXT PRIMARY KEY REFERENCES imoveis_selecionados(numero_bem) ON DELETE CASCADE,
                historico_chat JSONB NOT NULL DEFAULT '[]'::jsonb,
                analise_texto TEXT NULL,
                matricula_texto TEXT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        cur.execute(
            """
            ALTER TABLE imoveis_selecionados_ai_analise
            DROP CONSTRAINT IF EXISTS imoveis_selecionados_ai_analise_numero_bem_fkey
            """
        )
        conn.commit()
    finally:
        conn.close()


@lru_cache(maxsize=1)
def _garantir_tabela_prospeccao_responsaveis():
    conn, cur = conectar()
    try:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS imoveis_selecionados_responsaveis (
                numero_bem TEXT NOT NULL REFERENCES imoveis_selecionados(numero_bem) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                assigned_by INTEGER NULL,
                assigned_by_name TEXT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY (numero_bem, user_id)
            )
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_imoveis_sel_resp_numero_bem
            ON imoveis_selecionados_responsaveis (numero_bem, created_at DESC)
            """
        )
        conn.commit()
    finally:
        conn.close()


def listar_usuarios() -> list[dict]:
    _garantir_tabela_usuarios()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT
                id,
                name,
                email,
                role,
                pix_key,
                ai_access,
                is_active,
                created_at,
                updated_at,
                password_reset_required,
                invite_expires_at,
                (invite_token_hash IS NOT NULL) AS invite_pending
            FROM users
            ORDER BY created_at DESC
            """
        )
        rows = [dict(row) for row in cur.fetchall()]
        capabilities_por_usuario = _mapear_capacidades_por_usuario_cur(cur, [item["id"] for item in rows])
        for item in rows:
            item["capabilities"] = capabilities_por_usuario.get(item["id"], [])
        return rows
    finally:
        conn.close()


def criar_convite_usuario(
    nome: str,
    email: str,
    role: str = "prospector",
    is_active: bool = True,
    invite_hours: int = 72,
    pix_key: str | None = None,
    ai_access: bool = False,
    capabilities=None,
) -> dict:
    _garantir_tabela_usuarios()

    nome_norm = (nome or "").strip()
    if not nome_norm:
        raise ValueError("Nome obrigatório")
    email_norm = (email or "").strip().lower()
    if not email_norm:
        raise ValueError("E-mail obrigatório")
    role_norm = (role or "prospector").strip().lower()
    capabilities_norm = _normalizar_capacidades_usuario(capabilities, role_norm)
    role_norm = _derivar_role_primario(capabilities_norm, role_norm)
    pix_key_norm = (pix_key or "").strip() or None
    ai_access_bool = bool(ai_access)

    invite_hours = max(1, int(invite_hours or 72))
    invite_token = secrets.token_urlsafe(24)
    invite_token_hash = _hash_invite_token(invite_token)
    invite_expires_at = datetime.now(timezone.utc) + timedelta(hours=invite_hours)

    conn, cur = conectar()
    try:
        cur.execute(
            "SELECT id FROM users WHERE email = %s LIMIT 1",
            (email_norm,),
        )
        existing = cur.fetchone()

        if existing:
            cur.execute(
                """
                UPDATE users
                SET
                    name = %s,
                    role = %s,
                    pix_key = %s,
                    ai_access = %s,
                    is_active = %s,
                    invite_token_hash = %s,
                    invite_expires_at = %s,
                    invite_created_at = NOW(),
                    password_reset_required = TRUE,
                    updated_at = NOW()
                WHERE email = %s
                RETURNING id, name, email, role, pix_key, ai_access, is_active, invite_expires_at
                """,
                (nome_norm, role_norm, pix_key_norm, ai_access_bool, is_active, invite_token_hash, invite_expires_at, email_norm),
            )
        else:
            placeholder_hash = generate_password_hash(
                secrets.token_urlsafe(32),
                method="pbkdf2:sha256",
                salt_length=16,
            )
            cur.execute(
                """
                INSERT INTO users (
                    name,
                    email,
                    password_hash,
                    role,
                    pix_key,
                    ai_access,
                    is_active,
                    invite_token_hash,
                    invite_expires_at,
                    invite_created_at,
                    password_reset_required
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW(), TRUE)
                RETURNING id, name, email, role, pix_key, ai_access, is_active, invite_expires_at
                """,
                (
                    nome_norm,
                    email_norm,
                    placeholder_hash,
                    role_norm,
                    pix_key_norm,
                    ai_access_bool,
                    is_active,
                    invite_token_hash,
                    invite_expires_at,
                ),
            )

        user = cur.fetchone()
        _sincronizar_capacidades_usuario_cur(cur, user["id"], capabilities_norm, role_norm)
        conn.commit()
        result = dict(user)
        result["capabilities"] = capabilities_norm
        result["invite_token"] = invite_token
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def definir_senha_por_convite(email: str, token: str, nova_senha: str) -> dict:
    _garantir_tabela_usuarios()

    email_norm = (email or "").strip().lower()
    if not email_norm:
        raise ValueError("E-mail obrigatório")
    if not token:
        raise ValueError("Token obrigatório")
    if not nova_senha or len(nova_senha) < 8:
        raise ValueError("Senha deve ter pelo menos 8 caracteres")

    token_hash = _hash_invite_token(token)
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT id, name, email, role, invite_token_hash, invite_expires_at
            FROM users
            WHERE email = %s
            LIMIT 1
            """,
            (email_norm,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError("Convite inválido")
        if not row["invite_token_hash"] or row["invite_token_hash"] != token_hash:
            raise ValueError("Convite inválido")
        if row["invite_expires_at"] and row["invite_expires_at"] < datetime.now(timezone.utc):
            raise ValueError("Convite expirado")

        new_hash = generate_password_hash(nova_senha, method="pbkdf2:sha256", salt_length=16)
        cur.execute(
            """
            UPDATE users
            SET
                password_hash = %s,
                password_reset_required = FALSE,
                invite_token_hash = NULL,
                invite_expires_at = NULL,
                invite_created_at = NULL,
                is_active = TRUE,
                updated_at = NOW()
            WHERE id = %s
            RETURNING id, name, email, role, is_active
            """,
            (new_hash, row["id"]),
        )
        user = cur.fetchone()
        conn.commit()
        return dict(user)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def obter_usuario_por_email(email: str) -> dict | None:
    _garantir_tabela_usuarios()
    email_norm = (email or "").strip().lower()
    if not email_norm:
        return None

    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT id, name, email, password_hash, role, pix_key, ai_access, is_active, password_reset_required
            FROM users
            WHERE email = %s
            LIMIT 1
            """,
            (email_norm,),
        )
        row = cur.fetchone()
        if not row:
            return None
        payload = dict(row)
        payload["capabilities"] = _listar_capacidades_usuario_cur(cur, payload["id"])
        return payload
    finally:
        conn.close()


def obter_usuario_por_id(user_id: int) -> dict | None:
    # A inicialização de capacidades pode abrir sua própria conexão.
    _garantir_tabela_user_capabilities()
    conn, cur = conectar(autocommit=True)
    try:
        cur.execute(
            """
            SELECT u.id, u.name, u.email, u.role, u.pix_key, u.ai_access, u.is_active,
                   ARRAY(SELECT capability FROM user_capabilities
                         WHERE user_id = u.id ORDER BY capability) AS capabilities
            FROM users u
            WHERE u.id = %s
            """,
            (user_id,),
        )
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def atualizar_status_usuario(user_id: int, is_active: bool) -> None:
    _garantir_tabela_usuarios()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            UPDATE users
            SET is_active = %s
            WHERE id = %s
            """,
            (is_active, user_id),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def atualizar_usuario(
    user_id: int,
    nome: str,
    is_active: bool,
    pix_key: str | None = None,
    ai_access: bool = False,
    capabilities=None,
) -> dict | None:
    _garantir_tabela_usuarios()
    nome_norm = (nome or "").strip()
    if not nome_norm:
        raise ValueError("Nome obrigatório")
    pix_key_norm = (pix_key or "").strip() or None
    ai_access_bool = bool(ai_access)

    conn, cur = conectar()
    try:
        cur.execute("SELECT role FROM users WHERE id = %s", (user_id,))
        existing = cur.fetchone()
        if not existing:
            return None
        role_atual = existing["role"] if isinstance(existing, dict) else existing[0]
        capabilities_norm = _normalizar_capacidades_usuario(capabilities, role_atual)
        role_norm = _derivar_role_primario(capabilities_norm, role_atual)
        cur.execute(
            """
            UPDATE users
            SET
                name = %s,
                role = %s,
                pix_key = %s,
                ai_access = %s,
                is_active = %s,
                updated_at = NOW()
            WHERE id = %s
            RETURNING id, name, email, role, pix_key, ai_access, is_active, created_at, updated_at,
                      password_reset_required, invite_expires_at,
                      (invite_token_hash IS NOT NULL) AS invite_pending
            """,
            (nome_norm, role_norm, pix_key_norm, ai_access_bool, is_active, user_id),
        )
        row = cur.fetchone()
        _sincronizar_capacidades_usuario_cur(cur, user_id, capabilities_norm, role_norm)
        conn.commit()
        if not row:
            return None
        payload = dict(row)
        payload["capabilities"] = capabilities_norm
        return payload
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ======================================================
# 🔹 Funções para a tabela IMOVEIS
# ======================================================

def listar_imoveis():
    _garantir_coluna_foto()
    conn, cur = conectar()
    try:
        cur.execute("""
            SELECT
                im.id,
                im.nome,
                im.vendido,
                COALESCE(totais.total_investido, 0) AS total_investido,
                totais.periodo_inicio,
                totais.periodo_fim,
                COALESCE(grupos.lista, '[]'::jsonb) AS grupos,
                im.foto_url,
                im.endereco
            FROM imoveis im
            LEFT JOIN LATERAL (
                SELECT
                    COALESCE(SUM(l.valor), 0) AS total_investido,
                    MIN(l.data) AS periodo_inicio,
                    MAX(l.data) AS periodo_fim
                FROM lancamentos l
                LEFT JOIN categorias c ON c.id = l.id_categoria
                WHERE l.id_imovel = im.id
                  AND l.id_situacao = 1
                  AND (l.ativo IS DISTINCT FROM FALSE)
                  AND COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'
                  AND (c.id IS NULL OR c.id NOT IN (4, 8, 15, 18))
            ) totais ON TRUE
            LEFT JOIN LATERAL (
                SELECT jsonb_agg(jsonb_build_object('grupo', grupo, 'total', total) ORDER BY grupo) AS lista
                FROM (
                    SELECT
                        g.grupo,
                        SUM(l.valor) AS total
                    FROM lancamentos l
                    JOIN categorias c ON c.id = l.id_categoria
                    JOIN grupos g ON g.id = c.id_grupo
                    WHERE l.id_imovel = im.id
                      AND l.id_situacao = 1
                      AND (l.ativo IS DISTINCT FROM FALSE)
                      AND COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'
                      AND (c.id IS NULL OR c.id NOT IN (4, 8, 15, 18))
                    GROUP BY g.grupo
                    ORDER BY g.grupo
                ) dados
            ) grupos ON TRUE
            ORDER BY im.created_at DESC
        """)
        resultados = cur.fetchall()

        ids = [row["id"] for row in resultados]
        registros_por_imovel = defaultdict(list)

        if ids:
            cur.execute(
                """
                    SELECT
                        id_imovel,
                        id_grupo,
                        grupo,
                        valor_efetivado,
                        valor_em_contratacao,
                        valor_total,
                        orcamento
                    FROM vw_orcamento_execucao
                    WHERE id_imovel = ANY(%s)
                """,
                (ids,),
            )

            for registro in cur.fetchall():
                registros_por_imovel[registro["id_imovel"]].append(dict(registro))

        imoveis = []
        for row in resultados:
            item = dict(row)
            grupos = item.get("grupos")
            if isinstance(grupos, str):
                try:
                    grupos = json.loads(grupos)
                except json.JSONDecodeError:
                    grupos = []
            elif grupos is None:
                grupos = []
            item["grupos"] = grupos

            metricas = _metricas_por_imovel(
                registros_por_imovel.get(item["id"], []),
                item.get("ganho_capital"),
            )
            for chave, valor in metricas.items():
                item[chave] = float(valor)

            total_investido = _to_float(item.get("total_investido"))
            if total_investido == 0 and metricas["valor_efetivado"]:
                total_investido = float(metricas["valor_efetivado"])
            item["total_investido"] = total_investido
            item["totalInvestido"] = total_investido

            imoveis.append(item)

        return imoveis
    finally:
        conn.close()

def adicionar_imovel(nome, vendido):
    _garantir_coluna_foto()
    conn, cur = conectar()
    cur.execute("""
        INSERT INTO imoveis (nome, vendido) 
        VALUES (%s, %s) 
        RETURNING id
    """, (nome, vendido))
    imovel_id = cur.fetchone()[0]
    conn.commit()
    conn.close()
    return {"id": imovel_id, "nome": nome, "vendido": vendido, "foto_url": None}

def buscar_imovel_por_id(imovel_id):
    _garantir_coluna_foto()
    conn, cur = conectar()
    cur.execute("""
        SELECT id, created_at, nome, vendido, ganho_capital, corretagem, valor_venda, "bAtivo",
               endereco, cpf_ocupante, nome_ocupante, latitude, longitude, foto_url
        FROM imoveis
        WHERE id = %s
    """, (imovel_id,))
    
    resultado = cur.fetchone()
    if resultado:
        colunas = [desc[0] for desc in cur.description]
        conn.close()
        return dict(zip(colunas, resultado))
    
    conn.close()
    return None

def atualizar_imovel(
    imovel_id,
    nome=None,
    vendido=None,
    endereco=None,
    nome_ocupante=None,
    cpf_ocupante=None,
    latitude=None,
    longitude=None,
    corretagem=None,
    ganho_capital=None,
    valor_venda=None,
    foto_base64=None,
    remover_foto=False,
):
    _garantir_coluna_foto()
    imovel = buscar_imovel_por_id(imovel_id)
    if not imovel:
        return None

    nome = nome if nome is not None else imovel["nome"]
    vendido = vendido if vendido is not None else imovel["vendido"]
    endereco = endereco if endereco is not None else imovel["endereco"]
    nome_ocupante = nome_ocupante if nome_ocupante is not None else imovel["nome_ocupante"]

    cpf_ocupante = cpf_ocupante.strip() if cpf_ocupante else None
    latitude = float(latitude) if latitude not in (None, '', ' ') else imovel.get("latitude")
    longitude = float(longitude) if longitude not in (None, '', ' ') else imovel.get("longitude")
    corretagem = float(str(corretagem).replace(',', '.')) if corretagem not in (None, '', ' ') else imovel.get("corretagem")
    ganho_capital = float(str(ganho_capital).replace(',', '.')) if ganho_capital not in (None, '', ' ') else imovel.get("ganho_capital")
    valor_venda = float(str(valor_venda).replace(',', '.')) if valor_venda not in (None, '', ' ') else imovel.get("valor_venda")

    foto_atual = imovel.get("foto_url")
    nova_foto_url = foto_atual
    if foto_base64:
        nova_foto_url = _salvar_foto_base64(imovel_id, foto_base64, foto_atual)
    elif remover_foto and foto_atual:
        _remover_foto(foto_atual)
        nova_foto_url = None

    conn, cur = conectar()
    cur.execute("""
        UPDATE imoveis
        SET nome = %s,
            vendido = %s,
            endereco = %s,
            nome_ocupante = %s,
            cpf_ocupante = %s,
            latitude = %s,
            longitude = %s,
            corretagem = %s,
            ganho_capital = %s,
            valor_venda = %s,
            foto_url = %s
        WHERE id = %s
    """, (
        nome, vendido, endereco, nome_ocupante, cpf_ocupante,
        latitude, longitude, corretagem, ganho_capital, valor_venda,
        nova_foto_url, imovel_id
    ))

    conn.commit()
    conn.close()

    return {
        "id": imovel_id,
        "nome": nome,
        "vendido": vendido,
        "endereco": endereco,
        "nome_ocupante": nome_ocupante,
        "cpf_ocupante": cpf_ocupante,
        "latitude": latitude,
        "longitude": longitude,
        "corretagem": corretagem,
        "ganho_capital": ganho_capital,
        "valor_venda": valor_venda,
        "foto_url": nova_foto_url,
    }

def deletar_imovel(imovel_id):
    conn, cur = conectar()
    cur.execute("DELETE FROM imoveis WHERE id = %s", (imovel_id,))
    conn.commit()
    conn.close()
    return {"message": f"Imóvel {imovel_id} deletado com sucesso"}

# ======================================================
# 🔹 Funções para a tabela CATEGORIAS
# ======================================================

def listar_categorias():
    conn, cur = conectar()
    cur.execute("SELECT * FROM categorias ORDER BY created_at DESC")
    resultados = cur.fetchall()
    conn.close()
    return [dict(row) for row in resultados]

def adicionar_categoria(categoria, dc):
    conn, cur = conectar()
    cur.execute("""
        INSERT INTO categorias (categoria, dc) 
        VALUES (%s, %s) 
        RETURNING id
    """, (categoria, dc))
    categoria_id = cur.fetchone()[0]
    conn.commit()
    conn.close()
    return {"id": categoria_id, "categoria": categoria, "dc": dc}

def deletar_categoria(categoria_id):
    conn, cur = conectar()
    cur.execute("DELETE FROM categorias WHERE id = %s", (categoria_id,))
    conn.commit()
    conn.close()
    return {"message": f"Categoria {categoria_id} deletada com sucesso"}

# ======================================================
# 🔹 Funções para a tabela LANCAMENTOS
# ======================================================

def listar_lancamentos():
    _garantir_colunas_lancamentos_compartilhado()
    conn, cur = conectar()
    cur.execute("SELECT * FROM lancamentos ORDER BY data DESC")
    resultados = cur.fetchall()
    conn.close()
    return [dict(row) for row in resultados]


def _sincronizar_sequencia_lancamentos(cur):
    # O bloqueio impede INSERTs concorrentes durante a recuperação e o retry.
    cur.execute("SET LOCAL lock_timeout = '5s'")
    cur.execute("LOCK TABLE public.lancamentos IN SHARE ROW EXCLUSIVE MODE")
    cur.execute("""
        DO $$
        DECLARE
            sequencia REGCLASS;
            maior_id BIGINT;
            ultimo_id BIGINT;
        BEGIN
            sequencia := pg_get_serial_sequence('public.lancamentos', 'id')::REGCLASS;
            IF sequencia IS NULL THEN
                RAISE EXCEPTION 'A coluna lancamentos.id não possui sequência associada';
            END IF;
            SELECT MAX(id) INTO maior_id FROM public.lancamentos;
            EXECUTE format('SELECT last_value FROM %s', sequencia) INTO ultimo_id;
            IF maior_id IS NOT NULL AND ultimo_id <= maior_id THEN
                PERFORM setval(sequencia, maior_id, TRUE);
            END IF;
        END;
        $$;
    """)


def _executar_gravacao_lancamentos(gravar):
    """Recupera uma colisão do ID automático, repetindo a transação inteira."""
    conn, cur = conectar()
    try:
        for tentativa in range(2):
            try:
                if tentativa:
                    _sincronizar_sequencia_lancamentos(cur)
                resultado = gravar(cur)
                conn.commit()
                return resultado
            except UniqueViolation as exc:
                conflito_id = (
                    exc.diag.table_name == 'lancamentos'
                    and exc.diag.constraint_name in {
                        'lançamentos_pkey', 'lançamentos_id_key',
                        'lancamentos_pkey', 'lancamentos_id_key',
                    }
                )
                if tentativa or not conflito_id:
                    raise
                conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _validar_equalizacao_individual(cur, id_imovel, pagador, recebedor, valor):
    cur.execute('SELECT bloquear_financeiro_imovel(%s)', (id_imovel,))
    cur.execute("""SELECT user_id,percentual_participacao FROM imovel_socios
                   WHERE id_imovel=%s AND ativo=TRUE AND percentual_participacao>0""", (id_imovel,))
    socios = [dict(r) for r in cur.fetchall()]
    ids = {s['user_id'] for s in socios}
    pagador, recebedor = _to_int_or_none(pagador), _to_int_or_none(recebedor)
    if pagador == recebedor or pagador not in ids or recebedor not in ids:
        raise ValueError('Pagador e recebedor devem ser sócios ativos diferentes.')
    cur.execute("""SELECT id,data,descricao,valor,paid_by_user_id,beneficiary_user_id,
                          COALESCE(tipo_movimentacao,'despesa_imovel') AS tipo_movimentacao
                   FROM lancamentos WHERE id_imovel=%s AND id_situacao=1
                     AND ativo IS DISTINCT FROM FALSE""", (id_imovel,))
    posicao = _calcular_posicao_financeira_compartilhada(id_imovel, socios, [dict(r) for r in cur.fetchall()])
    saldos = {s['user_id']: _centavos_equalizacao(s['saldo_liquido']) for s in posicao['socios']}
    centavos = _centavos_equalizacao(valor)
    if centavos <= 0 or centavos > min(-saldos[pagador], saldos[recebedor]):
        raise ValueError('O valor excede o saldo atual entre esses sócios. Atualize os saldos antes de registrar.')


def adicionar_lancamento(
    data,
    id_imovel,
    id_categoria,
    id_situacao,
    descricao,
    valor,
    ativo,
    paid_by_user_id=None,
    beneficiary_user_id=None,
    tipo_movimentacao="despesa_imovel",
    created_by_user_id=None,
):
    _garantir_colunas_lancamentos_compartilhado()
    tipo_norm = _normalizar_tipo_movimentacao(tipo_movimentacao)

    def gravar(cur):
        paid_by_resolvido = _resolver_pagador_lancamento(
            cur, id_imovel, paid_by_user_id, tipo_norm
        )
        if tipo_norm == "equalizacao_socios":
            _validar_equalizacao_individual(cur, id_imovel, paid_by_resolvido, beneficiary_user_id, valor)
        cur.execute("""
            INSERT INTO lancamentos (
                data,
                id_imovel,
                id_categoria,
                id_situacao,
                descricao,
                valor,
                ativo,
                paid_by_user_id,
                beneficiary_user_id,
                tipo_movimentacao,
                created_by_user_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            data,
            id_imovel,
            id_categoria,
            id_situacao,
            descricao,
            valor,
            ativo,
            paid_by_resolvido,
            _to_int_or_none(beneficiary_user_id),
            tipo_norm,
            _to_int_or_none(created_by_user_id),
        ))
        return {"id": cur.fetchone()[0], "descricao": descricao, "valor": valor}

    return _executar_gravacao_lancamentos(gravar)


def adicionar_lancamentos_em_lote(lista_lancamentos):
    """Adiciona uma lista de lançamentos em lote, aceitando datas em
    DD/MM/YYYY ou YYYY-MM-DD, persistindo sempre em ISO (YYYY-MM-DD)."""
    _garantir_colunas_lancamentos_compartilhado()
    query = """
        INSERT INTO lancamentos (
            data,
            id_imovel,
            id_categoria,
            id_situacao,
            descricao,
            valor,
            ativo,
            paid_by_user_id,
            beneficiary_user_id,
            tipo_movimentacao,
            created_by_user_id
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """

    def gravar(cur):
        for lancamento in lista_lancamentos:
            data_str = lancamento.get('data', '').strip()
            data_formatada = converter_data(data_str)
            tipo_norm = _normalizar_tipo_movimentacao(lancamento.get("tipo_movimentacao"))
            id_imovel = lancamento['id_imovel']
            paid_by_resolvido = _resolver_pagador_lancamento(
                cur, id_imovel, lancamento.get("paid_by_user_id"), tipo_norm
            )

            if tipo_norm == "equalizacao_socios":
                _validar_equalizacao_individual(cur, id_imovel, paid_by_resolvido,
                                               lancamento.get("beneficiary_user_id"), lancamento["valor"])
            cur.execute(query, (
                data_formatada,
                id_imovel,
                lancamento.get('id_categoria', 0),
                lancamento.get('id_situacao', 1),
                lancamento['descricao'],
                lancamento['valor'],
                True,
                paid_by_resolvido,
                _to_int_or_none(lancamento.get("beneficiary_user_id")),
                tipo_norm,
                _to_int_or_none(lancamento.get("created_by_user_id")),
            ))

        return len(lista_lancamentos)

    return _executar_gravacao_lancamentos(gravar)


def excluir_lancamento(id_lancamento):
    conn, cur = conectar()

    try:
        with conn.cursor() as cur:
            query = "DELETE FROM lancamentos WHERE id = %s"
            cur.execute(query, (id_lancamento,))
        
        conn.commit()
        print(f"Lançamento {id_lancamento} excluído com sucesso.")

    except Exception as e:
        conn.rollback()
        print(f"Erro ao excluir lançamento: {e}")
        raise e

    finally:
        conn.close()

# ======================================================
# 🔹 Funções para Dashboard - Lançamentos Views
# ======================================================

def _normalizar_paginacao(limit, page, limit_padrao=50, limit_maximo=200):
    try:
        limit_val = int(limit)
    except (TypeError, ValueError):
        limit_val = limit_padrao
    limit_val = max(1, min(limit_maximo, limit_val))

    try:
        page_val = int(page)
    except (TypeError, ValueError):
        page_val = 1
    page_val = max(1, page_val)

    offset_val = (page_val - 1) * limit_val
    return limit_val, page_val, offset_val


def listar_participacoes_usuario(usuario_id):
    conn, cur = conectar()
    try:
        cur.execute('''SELECT id_imovel, percentual_participacao
                       FROM imovel_socios
                       WHERE user_id = %s AND ativo = TRUE
                         AND percentual_participacao > 0''', (usuario_id,))
        return {str(row['id_imovel']): float(row['percentual_participacao'])
                for row in cur.fetchall()}
    finally:
        conn.close()


def listar_lancamentos_imovel(id_imovel, *, filtros=None, limit=50, page=1):
    """Lista despesas e receitas ativas, com classificação pela situação."""
    filtros = filtros or {}
    limit_val, page_val, offset_val = _normalizar_paginacao(limit, page)
    condicoes = ["v.id_imovel = %s",
                 "COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'"]
    params = [id_imovel]
    busca = str(filtros.get('busca') or '').strip()[:200]
    if busca:
        condicoes.append("strpos(lower(COALESCE(v.descricao, '')), lower(%s)) > 0")
        params.append(busca)
    for campo, coluna in [('categoria', 'COALESCE(v.id_categoria, 0)'),
                          ('pagador', 'COALESCE(l.paid_by_user_id, 0)')]:
        valor = filtros.get(campo)
        if valor not in (None, ''):
            try:
                numero = int(valor)
                if numero < 0:
                    raise ValueError()
            except (TypeError, ValueError):
                raise ValueError('Categoria ou pagador inválido.')
            condicoes.append(f'{coluna} = %s')
            params.append(numero)
    datas = {}
    for campo, operador in [('inicio', '>='), ('fim', '<=')]:
        if filtros.get(campo):
            try:
                datas[campo] = datetime.strptime(filtros[campo], '%Y-%m-%d').date()
            except (TypeError, ValueError):
                raise ValueError('Informe uma data válida para o período.')
            condicoes.append(f'v.data {operador} %s')
            params.append(datas[campo])
    if datas.get('inicio') and datas.get('fim') and datas['inicio'] > datas['fim']:
        raise ValueError('A data inicial deve ser anterior à data final.')
    situacao = filtros.get('situacao')
    if situacao:
        if situacao not in ('confirmado', 'pendente'):
            raise ValueError('Situação inválida.')
        condicoes.append('v.confirmado = %s')
        params.append(situacao == 'confirmado')
    base = """WITH v AS (
        SELECT id AS id_lancamento, data, descricao, valor, id_imovel,
               id_categoria, id_situacao, COALESCE(id_situacao, 0) = 1 AS confirmado
        FROM lancamentos WHERE ativo IS DISTINCT FROM FALSE
    )"""
    joins = '''FROM v JOIN lancamentos l ON l.id = v.id_lancamento
        LEFT JOIN categorias c ON c.id = v.id_categoria
        LEFT JOIN users u ON u.id = l.paid_by_user_id'''
    where = ' WHERE ' + ' AND '.join(condicoes)
    conn, cur = conectar()
    try:
        # Uma única instrução mantém totais e página no mesmo snapshot.
        cur.execute(base + ''', filtrados AS (
            SELECT v.*, l.paid_by_user_id, l.beneficiary_user_id,
                   COALESCE(l.tipo_movimentacao, 'despesa_imovel') AS tipo_movimentacao,
                   c.categoria AS nome_categoria, COALESCE(u.name, u.email) AS paid_by_user_name
            ''' + joins + where + '''
        ), pagina AS (
            SELECT * FROM filtrados ORDER BY data DESC, id_lancamento DESC LIMIT %s OFFSET %s
        )
        SELECT COALESCE((SELECT json_agg(p ORDER BY p.data DESC, p.id_lancamento DESC) FROM pagina p), '[]'::json) AS items,
               COUNT(*) AS total,
               COUNT(*) FILTER (WHERE NOT confirmado) AS pendentes,
               COALESCE(SUM(valor) FILTER (WHERE confirmado), 0) AS soma
        FROM filtrados''', (*params, limit_val, offset_val))
        resultado = cur.fetchone() or {}
    finally:
        conn.close()
    return {
        'items': resultado.get('items') or [],
        'total': int(resultado.get('total') or 0),
        'summary': {
            'total': int(resultado.get('total') or 0),
            'pendentes': int(resultado.get('pendentes') or 0),
            'soma': float(resultado.get('soma') or 0),
        },
        'page': page_val, 'pageSize': limit_val,
    }


def listar_lancamentos_completos_view(id_imovel, *, limit=50, page=1):
    limit_val, page_val, offset_val = _normalizar_paginacao(limit, page)
    _garantir_colunas_lancamentos_compartilhado()
    backfill_lancamentos_paid_by_legacy()

    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT
                id_lancamento,
                v.data,
                v.descricao,
                v.valor,
                v.id_imovel,
                v.id_categoria,
                v.id_situacao,
                nome_imovel,
                nome_categoria,
                nome_situacao,
                l.paid_by_user_id,
                l.beneficiary_user_id,
                COALESCE(l.tipo_movimentacao, 'despesa_imovel') AS tipo_movimentacao,
                u_paid.name AS paid_by_user_name,
                u_paid.email AS paid_by_user_email,
                u_benef.name AS beneficiary_user_name,
                u_benef.email AS beneficiary_user_email,
                COUNT(*) OVER () AS total_registros
            FROM vw_lancamentos_completos v
            JOIN lancamentos l ON l.id = v.id_lancamento
            LEFT JOIN users u_paid ON u_paid.id = l.paid_by_user_id
            LEFT JOIN users u_benef ON u_benef.id = l.beneficiary_user_id
            WHERE v.id_imovel = %s
              AND COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'
            ORDER BY v.data DESC, id_lancamento DESC
            LIMIT %s OFFSET %s
            """,
            (id_imovel, limit_val, offset_val),
        )
        rows = cur.fetchall()

        cur.execute(
            """
            SELECT
                COUNT(*) AS total_registros,
                COALESCE(SUM(v.valor), 0) AS soma_valores,
                COUNT(DISTINCT nome_categoria) AS categorias_distintas
            FROM vw_lancamentos_completos v
            JOIN lancamentos l ON l.id = v.id_lancamento
            WHERE v.id_imovel = %s
              AND COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'
            """,
            (id_imovel,),
        )
        resumo = cur.fetchone() or {}
    finally:
        conn.close()

    total_registros = int(rows[0]["total_registros"]) if rows else int(resumo.get("total_registros") or 0)

    itens = []
    for row in rows:
        linha = dict(row)
        data_obj = linha.get("data")
        if data_obj:
            linha["data"] = data_obj.strftime("%d/%m/%Y")
        linha.pop("total_registros", None)
        itens.append(linha)

    return {
        "items": itens,
        "total": total_registros,
        "summary": {
            "total": int(resumo.get("total_registros") or 0),
            "soma": float(resumo.get("soma_valores") or 0),
            "categorias": int(resumo.get("categorias_distintas") or 0),
        },
        "page": page_val,
        "pageSize": limit_val,
    }


def listar_lancamentos_incompletos_view(id_imovel=None, *, limit=50, page=1):
    limit_val, page_val, offset_val = _normalizar_paginacao(limit, page)
    _garantir_colunas_lancamentos_compartilhado()
    backfill_lancamentos_paid_by_legacy()

    conn, cur = conectar()
    try:
        base_params = []
        filtros = []
        if id_imovel is not None:
            filtros.append("v.id_imovel = %s")
            base_params.append(id_imovel)
        filtros.append("COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'")

        where_clause = ""
        if filtros:
            where_clause = "WHERE " + " AND ".join(filtros)

        cur.execute(
            f"""
            SELECT
                v.id_lancamento,
                v.data,
                v.descricao,
                v.valor,
                v.id_imovel,
                v.id_categoria,
                v.id_situacao,
                v.nome_imovel,
                COALESCE(c.categoria, 'Sem categoria') AS nome_categoria,
                v.nome_situacao,
                l.paid_by_user_id,
                l.beneficiary_user_id,
                COALESCE(l.tipo_movimentacao, 'despesa_imovel') AS tipo_movimentacao,
                u_paid.name AS paid_by_user_name,
                u_paid.email AS paid_by_user_email,
                u_benef.name AS beneficiary_user_name,
                u_benef.email AS beneficiary_user_email,
                COUNT(*) OVER () AS total_registros
            FROM vw_lancamentos_incompletos v
            JOIN lancamentos l ON l.id = v.id_lancamento
            LEFT JOIN categorias c ON c.id = v.id_categoria
            LEFT JOIN users u_paid ON u_paid.id = l.paid_by_user_id
            LEFT JOIN users u_benef ON u_benef.id = l.beneficiary_user_id
            {where_clause}
            ORDER BY v.data DESC, v.id_lancamento DESC
            LIMIT %s OFFSET %s
            """,
            (*base_params, limit_val, offset_val),
        )
        rows = cur.fetchall()

        cur.execute(
            f"""
            SELECT
                COUNT(*) AS total_registros,
                COALESCE(SUM(v.valor), 0) AS soma_valores
            FROM vw_lancamentos_incompletos v
            JOIN lancamentos l ON l.id = v.id_lancamento
            {where_clause}
            """,
            tuple(base_params),
        )
        resumo = cur.fetchone() or {}
    finally:
        conn.close()

    total_registros = int(rows[0]["total_registros"]) if rows else int(resumo.get("total_registros") or 0)

    itens = []
    for row in rows:
        linha = dict(row)
        data_obj = linha.get("data")
        if data_obj:
            linha["data"] = data_obj.strftime("%d/%m/%Y")
        linha.pop("total_registros", None)
        itens.append(linha)

    return {
        "items": itens,
        "total": total_registros,
        "summary": {
            "total": int(resumo.get("total_registros") or 0),
            "soma": float(resumo.get("soma_valores") or 0),
        },
        "page": page_val,
        "pageSize": limit_val,
    }

# ======================================================
# 🔹 Funções Resumo Financeiro
# ======================================================

def listar_resumo_financeiro(id_imovel):
    conn, cur = conectar()
    cur.execute("""
        SELECT id_imovel, id_grupo, grupo, valor_efetivado, valor_em_contratacao, valor_total, orcamento
        FROM vw_orcamento_execucao
        WHERE id_imovel = %s
    """, (id_imovel,))
    resultados = cur.fetchall()
    colunas = [desc[0] for desc in cur.description]
    conn.close()

    return [dict(zip(colunas, row)) for row in resultados]

# ======================================================
# 🔹 Funções auxiliares — Atualização e últimos lançamentos
# ======================================================

def obter_data_ultima_atualizacao(id_imoveis_permitidos=None):
    """Retorna a maior data entre lançamentos confirmados (id_situacao = 1)
    com data menor ou igual à data atual. Retorna string DD/MM/AAAA ou None."""
    conn, cur = conectar()
    params = []
    sql = """
        SELECT MAX(data) AS ultima_data
        FROM lancamentos
        WHERE id_situacao = 1
          AND data <= CURRENT_DATE
    """
    if id_imoveis_permitidos is not None:
        ids = list(dict.fromkeys(id_imoveis_permitidos))
        if not ids:
            conn.close()
            return None
        sql += " AND id_imovel = ANY(%s)"
        params.append(ids)
    cur.execute(sql, tuple(params))
    row = cur.fetchone()
    conn.close()
    if not row or not row[0]:
        return None
    try:
        return row[0].strftime('%d/%m/%Y')
    except Exception:
        # Se vier como string ISO
        s = str(row[0])
        if '-' in s:
            partes = s.split('-')
            if len(partes) == 3:
                return f"{partes[2]}/{partes[1]}/{partes[0]}"
        return s


def listar_ultimos_lancamentos_confirmados(limit=10, id_imoveis_permitidos=None):
    """Lista os últimos lançamentos confirmados (id_situacao = 1),
    com data <= hoje, ordenados por data desc (e id desc), com nome do imóvel e categoria."""
    try:
        limit = int(limit)
    except Exception:
        limit = 10
    if limit < 1:
        limit = 1
    if limit > 50:
        limit = 50

    conn, cur = conectar()
    params = []
    sql = """
        SELECT l.data, l.descricao, l.valor, i.nome AS imovel, c.categoria AS categoria
        FROM lancamentos l
        JOIN imoveis i ON i.id = l.id_imovel
        JOIN categorias c ON c.id = l.id_categoria
        WHERE l.id_situacao = 1
          AND l.data <= CURRENT_DATE
          AND l.id_categoria <> 0
    """
    if id_imoveis_permitidos is not None:
        ids = list(dict.fromkeys(id_imoveis_permitidos))
        if not ids:
            conn.close()
            return []
        sql += " AND l.id_imovel = ANY(%s)"
        params.append(ids)
    sql += "\n        ORDER BY l.data DESC, l.id DESC\n        LIMIT %s"
    params.append(limit)
    cur.execute(sql, tuple(params))
    rows = cur.fetchall()
    conn.close()

    itens = []
    for r in rows:
        item = dict(r)
        d = item.get('data')
        if d:
            try:
                item['data'] = d.strftime('%d/%m/%Y')
            except Exception:
                s = str(d)
                if '-' in s:
                    partes = s.split('-')
                    if len(partes) == 3:
                        item['data'] = f"{partes[2]}/{partes[1]}/{partes[0]}"
                else:
                    item['data'] = s
        itens.append(item)
    return itens


def listar_totais_mensais_por_imovel(meses=6, categorias_excluidas=None, incluir_vendidos=True, id_imoveis_permitidos=None):
    """Retorna os totais desembolsados por mês (lancamentos confirmados), agrupados por imóvel."""

    try:
        meses = int(meses)
    except Exception:
        meses = 6
    meses = max(1, min(meses, 24))

    if categorias_excluidas is None:
        categorias_excluidas = [8, 15, 18]
    else:
        filtradas = []
        for item in categorias_excluidas:
            try:
                filtradas.append(int(item))
            except Exception:
                continue
        categorias_excluidas = filtradas

    intervalo = max(meses - 1, 0)

    conn, cur = conectar()
    try:
        base_sql = [
            "SELECT",
            "    DATE_TRUNC('month', l.data) AS mes,",
            "    i.id AS id_imovel,",
            "    i.nome AS nome_imovel,",
            "    SUM(l.valor) AS total",
            "FROM lancamentos l",
            "JOIN imoveis i ON i.id = l.id_imovel",
            "WHERE l.id_situacao = 1",
            "  AND (l.ativo IS DISTINCT FROM FALSE)",
            "  AND COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'",
        ]

        if not incluir_vendidos:
            base_sql.append("  AND (i.vendido IS DISTINCT FROM TRUE)")

        params = []

        if id_imoveis_permitidos is not None:
            ids = list(dict.fromkeys(id_imoveis_permitidos))
            if not ids:
                return []
            base_sql.append("  AND i.id = ANY(%s)")
            params.append(ids)

        if categorias_excluidas:
            base_sql.append("  AND (l.id_categoria IS NULL OR l.id_categoria NOT IN %s)")
            params.append(tuple(sorted(set(categorias_excluidas))))

        if intervalo > 0:
            base_sql.append(
                "  AND l.data >= DATE_TRUNC('month', CURRENT_DATE) - INTERVAL '1 month' * %s"
            )
            params.append(intervalo)

        base_sql.append("GROUP BY mes, i.id, i.nome")
        base_sql.append("ORDER BY mes ASC, i.nome ASC")

        sql = "\n".join(base_sql)

        cur.execute(sql, tuple(params))
        rows = cur.fetchall()
        resultados = []
        for mes, id_imovel, nome_imovel, total in rows:
            try:
                mes_iso = mes.strftime('%Y-%m-01')
            except Exception:
                mes_iso = str(mes)
            resultados.append(
                {
                    "mes": mes_iso,
                    "id_imovel": id_imovel,
                    "nome_imovel": nome_imovel,
                    "total": float(total or 0),
                }
            )
        return resultados
    finally:
        conn.close()


def listar_detalhes_gastos_mensais(id_imovel, mes, categorias_excluidas=None):
    if not id_imovel:
        raise ValueError("ID do imóvel é obrigatório")
    if not mes:
        raise ValueError("Parâmetro 'mes' é obrigatório no formato AAAA-MM")

    mes = str(mes).strip()
    if len(mes) >= 10:
        mes = mes[:7]

    try:
        inicio = datetime.strptime(mes, "%Y-%m").replace(day=1)
    except ValueError as exc:
        raise ValueError("Formato de mês inválido. Use AAAA-MM") from exc

    if inicio.month == 12:
        fim = inicio.replace(year=inicio.year + 1, month=1)
    else:
        fim = inicio.replace(month=inicio.month + 1)

    if categorias_excluidas is None:
        categorias_excluidas = [8, 15, 18]
    else:
        filtradas = []
        for item in categorias_excluidas:
            try:
                filtradas.append(int(item))
            except Exception:
                continue
        categorias_excluidas = filtradas

    conn, cur = conectar()
    try:
        cur.execute(
            "SELECT nome FROM imoveis WHERE id = %s",
            (id_imovel,),
        )
        row_imovel = cur.fetchone()
        if not row_imovel:
            raise ValueError("Imóvel não encontrado")
        nome_imovel = row_imovel[0]

        params = [id_imovel, inicio.date(), fim.date()]
        filtros_categoria = ""
        if categorias_excluidas:
            filtros_categoria = " AND (l.id_categoria IS NULL OR l.id_categoria NOT IN %s)"
            params.append(tuple(sorted(set(categorias_excluidas))))

        cur.execute(
            f"""
            SELECT
                g.id AS id_grupo,
                COALESCE(g.grupo, 'Sem grupo') AS nome_grupo,
                c.id AS id_categoria,
                COALESCE(c.categoria, 'Sem categoria') AS nome_categoria,
                SUM(l.valor) AS total
            FROM lancamentos l
            LEFT JOIN categorias c ON c.id = l.id_categoria
            LEFT JOIN grupos g ON g.id = c.id_grupo
            WHERE l.id_imovel = %s
              AND l.id_situacao = 1
              AND (l.ativo IS DISTINCT FROM FALSE)
              AND COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'
              AND l.data >= %s AND l.data < %s
              {filtros_categoria}
            GROUP BY g.id, nome_grupo, c.id, nome_categoria
            ORDER BY nome_grupo ASC, nome_categoria ASC
            """,
            tuple(params),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    grupos = {}
    total_geral = 0.0

    for row in rows:
        id_grupo = row["id_grupo"] if isinstance(row, dict) else row[0]
        nome_grupo = row["nome_grupo"] if isinstance(row, dict) else row[1]
        id_categoria = row["id_categoria"] if isinstance(row, dict) else row[2]
        nome_categoria = row["nome_categoria"] if isinstance(row, dict) else row[3]
        total_cat = float(row["total"] if isinstance(row, dict) else row[4] or 0)

        chave_grupo = id_grupo if id_grupo is not None else 0
        if chave_grupo not in grupos:
            grupos[chave_grupo] = {
                "id_grupo": id_grupo,
                "grupo": nome_grupo,
                "total_grupo": 0.0,
                "categorias": [],
            }

        grupos[chave_grupo]["categorias"].append(
            {
                "id_categoria": id_categoria,
                "categoria": nome_categoria,
                "total": total_cat,
            }
        )
        grupos[chave_grupo]["total_grupo"] += total_cat
        total_geral += total_cat

    detalhes = sorted(grupos.values(), key=lambda item: (-item["total_grupo"], item["grupo"]))
    for grupo in detalhes:
        grupo["categorias"] = sorted(
            grupo["categorias"],
            key=lambda item: (-item["total"], item["categoria"]),
        )

    return {
        "mes": inicio.strftime("%Y-%m-01"),
        "imovel": {
            "id": id_imovel,
            "nome": nome_imovel,
        },
        "total": total_geral,
        "grupos": detalhes,
    }


def listar_transacoes_mensais(id_imovel, mes, categoria_id=None):
    if not id_imovel:
        raise ValueError("ID do imóvel é obrigatório")
    if not mes:
        raise ValueError("Parâmetro 'mes' é obrigatório no formato AAAA-MM")

    mes = str(mes).strip()
    if len(mes) >= 10:
        mes = mes[:7]

    try:
        inicio = datetime.strptime(mes, "%Y-%m").replace(day=1)
    except ValueError as exc:
        raise ValueError("Formato de mês inválido. Use AAAA-MM") from exc

    if inicio.month == 12:
        fim = inicio.replace(year=inicio.year + 1, month=1)
    else:
        fim = inicio.replace(month=inicio.month + 1)

    conn, cur = conectar()
    try:
        params = [id_imovel, inicio.date(), fim.date()]
        filtro_categoria = ""
        if categoria_id is not None:
            filtro_categoria = " AND c.id = %s"
            params.append(int(categoria_id))

        cur.execute(
            f"""
            SELECT
                l.id,
                l.data,
                l.descricao,
                l.valor,
                c.id AS id_categoria,
                COALESCE(c.categoria, 'Sem categoria') AS categoria,
                g.id AS id_grupo,
                COALESCE(g.grupo, 'Sem grupo') AS grupo
            FROM lancamentos l
            LEFT JOIN categorias c ON c.id = l.id_categoria
            LEFT JOIN grupos g ON g.id = c.id_grupo
            WHERE l.id_imovel = %s
              AND l.id_situacao = 1
              AND (l.ativo IS DISTINCT FROM FALSE)
              AND COALESCE(l.tipo_movimentacao, 'despesa_imovel') <> 'equalizacao_socios'
              AND l.data >= %s AND l.data < %s
              {filtro_categoria}
            ORDER BY l.data DESC, l.id DESC
            """,
            tuple(params),
        )
        rows = cur.fetchall()
    finally:
        conn.close()

    transacoes = []
    for row in rows:
        data_valor = row["data"]
        if hasattr(data_valor, "strftime"):
            data_formatada = data_valor.strftime("%d/%m/%Y")
        else:
            data_formatada = str(data_valor)

        transacoes.append(
            {
                "id": row["id"],
                "data": data_formatada,
                "descricao": row["descricao"],
                "valor": float(row["valor"] or 0),
                "id_categoria": row["id_categoria"],
                "categoria": row["categoria"],
                "id_grupo": row["id_grupo"],
                "grupo": row["grupo"],
            }
        )

    return transacoes

# ======================================================
# 🔹 Resumo agregado dos imóveis
# ======================================================

def listar_resumo_imoveis(incluir_vendidos=True, id_imoveis_permitidos=None):
    filtros = []
    params = []
    if not incluir_vendidos:
        filtros.append("i.vendido IS DISTINCT FROM TRUE")
    if id_imoveis_permitidos is not None:
        ids = list(dict.fromkeys(id_imoveis_permitidos))
        if not ids:
            return {
                "totalEfetivado": 0.0,
                "totalAInvestir": 0.0,
                "lucroProjetado": 0.0,
                "investimentoTotal": 0.0,
                "imoveisConsiderados": 0,
            }
        filtros.append("i.id = ANY(%s)")
        params.append(ids)
    where_clause = f"WHERE {' AND '.join(filtros)}" if filtros else ""
    conn, cur = conectar()

    query = f"""
        WITH base AS (
            SELECT
                i.id AS id_imovel,
                COALESCE(i.ganho_capital, 0.15) AS ganho_capital,
                COALESCE(o.id_grupo, 0) AS id_grupo,
                COALESCE(o.valor_efetivado, 0) AS valor_efetivado,
                COALESCE(o.valor_em_contratacao, 0) AS valor_em_contratacao,
                COALESCE(o.orcamento, 0) AS orcamento
            FROM vw_orcamento_execucao o
            JOIN imoveis i ON i.id = o.id_imovel
            {where_clause}
        ), per_imovel AS (
            SELECT
                id_imovel,
                MAX(ganho_capital) AS ganho_capital,
                SUM(CASE WHEN id_grupo NOT IN (6,7,8,9)
                    THEN GREATEST(orcamento, valor_efetivado + valor_em_contratacao)
                    ELSE 0 END) AS investimento_total,
                SUM(CASE WHEN id_grupo NOT IN (6,7,8,9)
                    THEN valor_efetivado ELSE 0 END) AS valor_efetivado,
                SUM(CASE WHEN id_grupo NOT IN (6,7,8,9)
                    THEN GREATEST(orcamento, valor_efetivado + valor_em_contratacao) - valor_efetivado
                    ELSE 0 END) AS saldo_a_investir,
                SUM(CASE WHEN id_grupo = 6
                    THEN GREATEST(orcamento, valor_efetivado + valor_em_contratacao)
                    ELSE 0 END) AS total_grupo6,
                SUM(CASE WHEN id_grupo = 7
                    THEN GREATEST(orcamento, valor_efetivado + valor_em_contratacao)
                    ELSE 0 END) AS total_grupo7,
                SUM(CASE WHEN id_grupo = 8
                    THEN GREATEST(orcamento, valor_efetivado + valor_em_contratacao)
                    ELSE 0 END) AS total_grupo8,
                SUM(CASE WHEN id_grupo = 9
                    THEN GREATEST(orcamento, valor_efetivado + valor_em_contratacao)
                    ELSE 0 END) AS total_grupo9
            FROM base
            GROUP BY id_imovel
        )
        SELECT
            COALESCE(SUM(valor_efetivado), 0) AS total_efetivado,
            COALESCE(SUM(saldo_a_investir), 0) AS total_a_investir,
            COALESCE(SUM(investimento_total), 0) AS investimento_total,
            COALESCE(SUM(
                (
                    total_grupo8 - (investimento_total + total_grupo6) - total_grupo7
                ) - GREATEST(
                    total_grupo9,
                    CASE
                        WHEN (total_grupo8 - (investimento_total + total_grupo6) - total_grupo7) > 0
                            THEN (total_grupo8 - (investimento_total + total_grupo6) - total_grupo7) * ganho_capital
                        ELSE 0
                    END
                )
            ), 0) AS lucro_projetado,
            COUNT(*) AS imoveis_considerados
        FROM per_imovel;
    """

    cur.execute(query, tuple(params))
    row = cur.fetchone()
    conn.close()

    if not row:
        total_efetivado = total_a_investir = lucro_projetado = investimento_total = 0.0
        imoveis_considerados = 0
    else:
        total_efetivado = float(row["total_efetivado"] or 0)
        total_a_investir = float(row["total_a_investir"] or 0)
        lucro_projetado = float(row["lucro_projetado"] or 0)
        investimento_total = float(row["investimento_total"] or 0)
        imoveis_considerados = int(row["imoveis_considerados"] or 0)

    return {
        "totais": {
            "total_efetivado": round(total_efetivado, 2),
            "total_a_investir": round(total_a_investir, 2),
            "lucro_projetado": round(lucro_projetado, 2),
            "investimento_total": round(investimento_total, 2),
            "imoveis_considerados": imoveis_considerados,
            "inclui_vendidos": incluir_vendidos,
        }
    }

# ======================================================
# 🔹 Funções para ORÇAMENTOS
# ======================================================

def listar_orcamentos_por_imovel(id_imovel):
    conn, cur = conectar()

    # Orçamentos já existentes para o imóvel
    cur.execute("""
        SELECT o.id_imovel, o.id_grupo, COALESCE(o.orcamento, 0) AS orcamento, g.grupo AS descricao
        FROM orcamentos o
        INNER JOIN grupos g ON o.id_grupo = g.id
        WHERE o.id_imovel = %s
    """, (id_imovel,))
    orcamentos = cur.fetchall()

    # Grupos que ainda não possuem orçamento para o imóvel
    cur.execute("""
        SELECT g.id, g.grupo 
        FROM grupos g
        WHERE g.id NOT IN (
            SELECT id_grupo FROM orcamentos WHERE id_imovel = %s
        )
    """, (id_imovel,))
    grupos_sem_orcamento = cur.fetchall()

    conn.close()

    # Adiciona grupos sem orçamento com valor zero
    lista_orcamentos = [
        {
            "id_imovel": id_imovel,
            "id_grupo": row[0],
            "orcamento": 0.0,
            "descricao": row[1]
        } for row in grupos_sem_orcamento
    ]

    # Adiciona os orçamentos existentes
    for row in orcamentos:
        lista_orcamentos.append({
            "id_imovel": row[0],
            "id_grupo": row[1],
            "orcamento": float(row[2]),
            "descricao": row[3]
        })

    return lista_orcamentos


# ======================================================
# 🔹 PROSPECÇÕES (Supabase)
# ======================================================


def _normalizar_lista_fotos_prospeccao(payload):
    if not isinstance(payload, dict):
        return []

    candidatos = [
        "fotos",
        "fotos_url",
        "fotos_urls",
        "fotos_imovel",
        "imagens",
        "imagens_url",
        "imagens_urls",
        "galeria_fotos",
        "galeria_imagens",
        "image_urls",
    ]
    urls_unicas = []
    vistos = set()

    def adicionar_url(url):
        if not url:
            return
        valor = f"{url}".strip()
        if not valor or valor in vistos:
            return
        vistos.add(valor)
        urls_unicas.append(valor)

    def processar(valor):
        if not valor:
            return
        if isinstance(valor, str):
            texto = valor.strip()
            if not texto:
                return
            if texto.startswith("["):
                try:
                    import json
                    processar(json.loads(texto))
                    return
                except Exception:
                    pass
            adicionar_url(texto)
            return
        if isinstance(valor, dict):
            for chave in ("url", "src", "href", "imagem", "image_url", "foto_url"):
                if valor.get(chave):
                    adicionar_url(valor.get(chave))
            return
        if isinstance(valor, (list, tuple, set)):
            for item in valor:
                processar(item)

    for chave in candidatos:
        processar(payload.get(chave))

    for chave in [
        "foto_principal",
        "foto_principal_url",
        "imagem_principal",
        "imagem_principal_url",
        "foto_url",
        "image_url",
        "thumbnail_url",
        "preview_url",
    ]:
        adicionar_url(payload.get(chave))

    return urls_unicas


def _normalizar_lista_fotos_valores(*values):
    urls_unicas = []
    vistos = set()

    def adicionar(url):
        if not url:
            return
        valor = f"{url}".strip()
        if not valor or valor in vistos:
            return
        vistos.add(valor)
        urls_unicas.append(valor)

    for value in values:
        if not value:
            continue
        if isinstance(value, str):
            adicionar(value)
            continue
        if isinstance(value, dict):
            for chave in ("url", "src", "href", "imagem", "image_url", "foto_url"):
                adicionar(value.get(chave))
            continue
        if isinstance(value, (list, tuple, set)):
            for item in value:
                if isinstance(item, dict):
                    for chave in ("url", "src", "href", "imagem", "image_url", "foto_url"):
                        adicionar(item.get(chave))
                else:
                    adicionar(item)
    return urls_unicas


def _float_or_none(value):
    return float(value) if value is not None else None


def _int_or_none(value):
    return int(value) if value is not None else None


def _iso_or_none(value):
    return value.isoformat() if value is not None else None


def _build_avaliacao_dict(row):
    if not row or row.get("avaliacao_numero_bem") is None:
        return None
    return {
        "numero_bem": row["avaliacao_numero_bem"],
        "preco_m2_regiao": _float_or_none(row["preco_m2_regiao"]),
        "fonte_pesquisa": row["fonte_pesquisa"],
        "valor_estimado_venda": _float_or_none(row["avaliacao_valor_estimado_venda"]),
        "custo_aquisicao_est": _float_or_none(row["custo_aquisicao_est"]),
        "custo_reforma_est": _float_or_none(row["custo_reforma_est"]),
        "custo_desocupacao_est": _float_or_none(row["custo_desocupacao_est"]),
        "lucro_estimado": _float_or_none(row["lucro_estimado"]),
        "retorno_pct": _float_or_none(row["retorno_pct"]),
        "score_total": _int_or_none(row["score_total"]),
        "score_desconto": _int_or_none(row["score_desconto"]),
        "score_liquidez": _int_or_none(row["score_liquidez"]),
        "score_risco": _int_or_none(row["score_risco"]),
        "score_regiao": _int_or_none(row["score_regiao"]),
        "resumo_ia": row["resumo_ia"],
        "pesquisado_em": _iso_or_none(row["pesquisado_em"]),
    }


def _build_prefill_analise_motor2(imovel, avaliacao):
    valor_base_operacao = _to_float(
        (imovel or {}).get("valor_venda")
        or (imovel or {}).get("valor_minimo")
        or (imovel or {}).get("valor_avaliacao")
    )
    valor_estimado_venda = _to_float((avaliacao or {}).get("valor_estimado_venda"))
    financia = bool((imovel or {}).get("financia"))

    inputs = calcular_analise_prospeccao({
        "valor_base_operacao": valor_base_operacao,
        "tempo_operacao_meses": 12,
        "valor_maximo_lance": valor_base_operacao,
        "percentual_financiamento": 90.0 if financia else 0.0,
        "prestacao_mensal_financiamento": 0.0,
        "valor_estimado_venda": valor_estimado_venda,
        "reforma": _to_float((avaliacao or {}).get("custo_reforma_est")) or 10000.0,
        "condominio_atraso": 0.0,
        "iptu_atraso": 800.0,
        "desocupacao": _to_float((avaliacao or {}).get("custo_desocupacao_est")) or 0.0,
        "itbi_percentual": 3.0,
        "itbi_valor": valor_base_operacao * 0.03 if valor_base_operacao > 0 else 0.0,
        "documentacao": 3000.0,
        "manutencao_agua_mensal": 100.0,
        "manutencao_luz_mensal": 80.0,
        "manutencao_condominio_mensal": 0.0,
        "manutencao_iptu_mensal": 40.0,
        "comissao_leiloeiro_percentual": 5.0,
        "comissao_leiloeiro_valor": valor_base_operacao * 0.05 if valor_base_operacao > 0 else 0.0,
        "comissao_corretor_percentual": 6.0,
        "comissao_corretor_valor": valor_estimado_venda * 0.06 if valor_estimado_venda > 0 else 0.0,
        "ganho_capital_percentual": 15.0,
        "ganho_capital_valor": 0.0,
    })
    return inputs


def _ultimo_visto_sql(alias):
    # O snapshot pode avançar com uma cópia indisponível. A data vem da presença registrada.
    return f"""
        CASE WHEN {alias}.presente_ultima_captura IS FALSE THEN COALESCE(
            (SELECT c.concluida_em
             FROM prospeccao_capturas c
             JOIN prospeccao_captura_itens i
               ON i.captura_id = c.id AND i.numero_bem = {alias}.numero_bem
             WHERE c.fonte = {alias}.fonte AND c.uf = TRIM({alias}.uf)
               AND c.completa AND c.status = 'concluida'
             ORDER BY c.concluida_em DESC, c.iniciada_em DESC, c.id DESC
             LIMIT 1),
            (SELECT h.coletado_em FROM imoveis_prospeccao h
             WHERE h.numero_bem = {alias}.numero_bem AND h.fonte = {alias}.fonte
               AND TRIM(h.uf) = TRIM({alias}.uf) AND h.disponivel IS TRUE
             ORDER BY h.coletado_em DESC LIMIT 1)
        ) END
    """


def _contexto_oferta_resposta(row):
    contexto = row.get("contexto_oferta") or {}
    motivos = row.get("motivos_revisao") or []
    return {
        "etapa_recomendada": contexto.get("etapa_recomendada"),
        "lance_recomendado": contexto.get("lance_recomendado"),
        "data_recomendada": contexto.get("data_recomendada"),
        "presente_ultima_captura": contexto.get("presente_ultima_captura"),
        "captura_concluida_em": contexto.get("captura_concluida_em"),
        "ultimo_visto_em": _iso_or_none(row.get("ultimo_visto_em")),
        "precisa_revisao": bool(motivos),
        "motivos_revisao": motivos,
    }


def _normalizar_busca_prospeccao(texto):
    texto = "".join(
        caractere for caractere in unicodedata.normalize("NFD", texto.lower())
        if not unicodedata.combining(caractere)
    )
    texto = re.sub(r"(?<!\S)sto\.?(?=\s|$)", "santo", texto)
    return " ".join(texto.split())


def _expressao_busca_prospeccao(campo):
    # Os campos são expressões internas. Termos digitados usam parâmetros SQL.
    sem_acentos = f"regexp_replace(normalize(lower({campo}), NFD), U&'[\\0300-\\036f]', '', 'g')"
    return f"regexp_replace({sem_acentos}, '(^|[[:space:]])sto[.]?([[:space:]]|$)', '\\1santo\\2', 'g')"


def listar_sugestoes_prospeccao(busca, ufs=None, categoria=None):
    termo = _normalizar_busca_prospeccao(busca).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    if len(termo) < 2 and categoria != "cidade":
        return []
    params = []
    where = ""
    if ufs:
        where = " WHERE uf = ANY(%s)"
        params.append(ufs)
    normalizado = _expressao_busca_prospeccao("valor")
    filtro_categoria = " AND categoria = %s" if categoria else ""
    query = f"""
        WITH base AS (
            SELECT cidade, bairro, tipo_imovel
            FROM vw_imoveis_prospeccao_latest{where}
        ), candidatos AS (
            SELECT 'cidade' AS categoria, cidade AS valor FROM base
            UNION SELECT 'bairro', bairro FROM base
            UNION SELECT 'tipo', tipo_imovel FROM base
        )
        SELECT categoria, valor FROM candidatos
        WHERE NULLIF(BTRIM(valor), '') IS NOT NULL
          AND {normalizado} LIKE %s ESCAPE '\\'{filtro_categoria}
        ORDER BY CASE WHEN {normalizado} = %s THEN 0
                      WHEN {normalizado} LIKE %s ESCAPE '\\' THEN 1 ELSE 2 END,
                 categoria, valor
        LIMIT 8
    """
    params.append(f"%{termo}%")
    if categoria:
        params.append(categoria)
    params.extend([_normalizar_busca_prospeccao(busca), f"{termo}%"])
    conn, cur = conectar()
    try:
        cur.execute(query, params)
        return [{"categoria": row[0], "valor": row[1]} for row in cur.fetchall()]
    finally:
        conn.close()


def listar_prospeccoes_capturados(
    limit=50,
    offset=0,
    ufs=None,
    fontes=None,
    modalidades=None,
    status=None,
    financia=None,
    cidades=None,
    order_by="coletado_em",
    order_dir="desc",
    score_min=None,
    roi_min=None,
    somente_com_avaliacao=False,
    presenca="presentes",
    somente_revisao=False,
    busca=None,
    lance_min=None,
    lance_max=None,
    avaliados=None,
    oportunidade=False,
    busca_campo="",
    diagnostico=None,
):
    if presenca not in {"presentes", "ausentes", "todos"}:
        raise ValueError("Filtro de presença inválido")
    inicio = time.perf_counter()
    _garantir_tabela_ai_analise()
    apos_schema = time.perf_counter()
    if somente_revisao:
        fonte_base = """
            FROM vw_prospeccoes_contexto p
        """
        presenca_sql = "p.presente_ultima_captura"
        motivos_sql = f"prospeccao_motivos_revisao(to_jsonb(p), {PROSPECCAO_AVALIACAO_VALIDADE_DIAS})"
        recomendacao = "p"
    else:
        fonte_base = """
            FROM imoveis_prospeccao p
            JOIN (
                SELECT numero_bem, MAX(coletado_em) AS coletado_em
                FROM imoveis_prospeccao
                GROUP BY numero_bem
            ) ultima USING (numero_bem, coletado_em)
            LEFT JOIN capturas_recentes c ON c.fonte = p.fonte AND c.uf = TRIM(p.uf)
            LEFT JOIN prospeccao_captura_itens i ON i.captura_id = c.id AND i.numero_bem = p.numero_bem
        """
        presenca_sql = "CASE WHEN c.id IS NULL THEN NULL ELSE i.numero_bem IS NOT NULL END"
        motivos_sql = "NULL::text[]"
        recomendacao = "recomendada"
        if not oportunidade and order_by in {"valor", "valor_minimo", "ultima_disputa"}:
            fonte_base += """
                LEFT JOIN LATERAL prospeccao_melhor_etapa(to_jsonb(p))
                    AS recomendada(etapa, lance_recomendado, data_recomendada) ON TRUE
            """
        else:
            recomendacao = None

    lance_recomendado_sql = f"{recomendacao}.lance_recomendado" if recomendacao else "NULL::numeric"
    data_recomendada_sql = f"{recomendacao}.data_recomendada" if recomendacao else "NULL::timestamptz"
    base_cte = f"""
        WITH capturas_recentes AS (
            SELECT DISTINCT ON (fonte, uf) id, fonte, uf
            FROM prospeccao_capturas
            WHERE completa AND status = 'concluida'
            ORDER BY fonte, uf, concluida_em DESC, iniciada_em DESC, id DESC
        ), base AS (
            SELECT
                p.numero_bem, p.coletado_em, p.tipo_venda, p.tipo_imovel, p.uf,
                p.cidade, p.bairro, p.detalhes, p.fonte, p.disponivel, p.financia,
                {presenca_sql} AS presente_ultima_captura,
                {motivos_sql} AS motivos_revisao,
                {lance_recomendado_sql} AS valor_minimo,
                {data_recomendada_sql} AS ultima_disputa,
                av.numero_bem AS avaliacao_numero_bem,
                av.score_total, av.retorno_pct,
                (av.numero_bem IS NOT NULL OR NULLIF(BTRIM(ai_a.analise_texto), '') IS NOT NULL
                    OR NULLIF(BTRIM(ai_a.matricula_texto), '') IS NOT NULL
                    OR jsonb_path_exists(COALESCE(ai_a.historico_chat, '[]'::jsonb),
                        '$[*] ? (@.role == "assistant" && @.content != "")')) AS avaliado,
                melhor.valor AS melhor_lance,
                melhor.data AS melhor_data
            {fonte_base}
            LEFT JOIN avaliacoes av ON av.numero_bem = p.numero_bem
            LEFT JOIN imoveis_selecionados_ai_analise ai_a ON ai_a.numero_bem = p.numero_bem
            LEFT JOIN LATERAL (
                SELECT valor, data FROM (VALUES
                    (p.valor_leilao_1, p.data_leilao_1),
                    (p.valor_leilao_2, p.data_leilao_2),
                    (p.valor_venda, COALESCE(p.data_licitacao_aberta, p.data_hora_encerramento))
                ) etapas(valor, data)
                WHERE valor > 0
                ORDER BY valor, data NULLS LAST LIMIT 1
            ) melhor ON TRUE
        )
    """
    detalhes_sql = f"""
            SELECT
                p.numero_bem,
                p.presente_ultima_captura,
                {_ultimo_visto_sql("p")} AS ultimo_visto_em,
                to_jsonb(p) AS contexto_oferta,
                prospeccao_motivos_revisao(to_jsonb(p), {PROSPECCAO_AVALIACAO_VALIDADE_DIAS}) AS motivos_revisao,
                p.coletado_em,
                p.tipo_venda,
                p.tipo_imovel,
                p.uf,
                p.cidade,
                p.bairro,
                p.endereco,
                p.valor_venda,
                p.valor_avaliacao,
                p.desconto,
                p.detalhes,
                p.disponivel,
                p.financia,
                p.valor_leilao_1,
                p.valor_leilao_2,
                p.data_leilao_1,
                p.data_leilao_2,
                p.data_licitacao_aberta,
                p.data_hora_encerramento,
                p.lance_atual,
                p.link_consulta,
                p.fonte,
                fotos_rel.foto_url AS foto_rel_url,
                fotos_rel.fotos AS fotos_rel,
                av.numero_bem AS avaliacao_numero_bem,
                av.preco_m2_regiao,
                av.fonte_pesquisa,
                av.valor_estimado_venda AS avaliacao_valor_estimado_venda,
                av.custo_aquisicao_est,
                av.custo_reforma_est,
                av.custo_desocupacao_est,
                av.lucro_estimado,
                av.retorno_pct,
                av.score_total,
                av.score_desconto,
                av.score_liquidez,
                av.score_risco,
                av.score_regiao,
                av.resumo_ia,
                av.pesquisado_em,
                a.numero_bem AS analise_numero_bem,
                a.link_google_maps,
                a.valor_base_operacao,
                a.tempo_operacao_meses,
                a.valor_maximo_lance,
                a.percentual_financiamento,
                a.prestacao_mensal_financiamento,
                a.valor_estimado_venda,
                a.reforma,
                a.condominio_atraso,
                a.iptu_atraso,
                a.desocupacao,
                a.itbi_percentual,
                a.itbi_valor,
                a.documentacao,
                a.manutencao_agua_mensal,
                a.manutencao_luz_mensal,
                a.manutencao_condominio_mensal,
                a.manutencao_iptu_mensal,
                a.comissao_leiloeiro_percentual,
                a.comissao_leiloeiro_valor,
                a.comissao_corretor_percentual,
                a.comissao_corretor_valor,
                a.ganho_capital_percentual,
                a.ganho_capital_valor,
                ai_a.numero_bem AS ai_analise_numero_bem,
                pagina.avaliado,
                EXISTS (SELECT 1 FROM ia_jobs j WHERE j.numero_bem = p.numero_bem
                    AND j.status IN ('pending', 'processing')
                    AND COALESCE(j.updated_at, j.created_at) >= now() - interval '20 minutes') AS analise_solicitada,
                pagina.melhor_lance,
                pagina.melhor_data,
                to_jsonb(p) AS raw_payload,
                p.lance_recomendado AS valor_minimo,
                p.data_recomendada AS ultima_disputa,
                pagina.posicao
            FROM pagina
            CROSS JOIN LATERAL (
                SELECT contexto.* FROM vw_prospeccoes_contexto contexto
                WHERE contexto.numero_bem = pagina.numero_bem
                -- Mantém a consulta de contexto parametrizada por imóvel da página.
                OFFSET 0
            ) p
            LEFT JOIN LATERAL (
                SELECT
                    (array_agg(f.url ORDER BY COALESCE(f.ordem, 999999), f.url))[1] AS foto_url,
                    array_agg(f.url ORDER BY COALESCE(f.ordem, 999999), f.url) AS fotos
                FROM imoveis_fotos f
                WHERE f.numero_bem = p.numero_bem
            ) fotos_rel ON TRUE
            LEFT JOIN avaliacoes av
                ON av.numero_bem = p.numero_bem
            LEFT JOIN imoveis_selecionados_analise a
                ON a.numero_bem = p.numero_bem
            LEFT JOIN imoveis_selecionados_ai_analise ai_a
                ON ai_a.numero_bem = p.numero_bem
    """
    conditions = []
    params = []

    if somente_revisao:
        conditions.append("cardinality(motivos_revisao) > 0")

    if ufs:
        placeholders = ",".join(["LOWER(%s)"] * len(ufs))
        conditions.append(f"LOWER(uf) IN ({placeholders})")
        params.extend([item.lower() for item in ufs])
    if fontes:
        placeholders = ",".join(["LOWER(%s)"] * len(fontes))
        conditions.append(f"LOWER(fonte) IN ({placeholders})")
        params.extend([item.lower() for item in fontes])
    if modalidades:
        placeholders = ",".join(["LOWER(%s)"] * len(modalidades))
        conditions.append(f"LOWER(tipo_venda) IN ({placeholders})")
        params.extend([item.lower() for item in modalidades])
    status_list = status
    if status_list:
        values = []
        for s in status_list:
            if isinstance(s, str) and s.lower() == "disponivel":
                values.append(True)
            elif isinstance(s, str) and s.lower() == "indisponivel":
                values.append(False)
        if values:
            placeholders = ",".join(["%s"] * len(values))
            conditions.append(f"disponivel IN ({placeholders})")
            params.extend(values)
    if financia:
        values = []
        for f in financia:
            if isinstance(f, str) and f.lower() in {"sim", "true", "1"}:
                values.append(True)
            elif isinstance(f, str) and f.lower() in {"nao", "não", "false", "0"}:
                values.append(False)
        if values:
            placeholders = ",".join(["%s"] * len(values))
            conditions.append(f"financia IN ({placeholders})")
            params.extend(values)
    if cidades:
        placeholders = ",".join(["%s"] * len(cidades))
        conditions.append(f"{_expressao_busca_prospeccao('cidade')} IN ({placeholders})")
        params.extend([_normalizar_busca_prospeccao(item) for item in cidades])
    if score_min is not None and not somente_revisao:
        conditions.append("COALESCE(score_total, 0) >= %s")
        params.append(score_min)
    if roi_min is not None and not somente_revisao:
        conditions.append("COALESCE(retorno_pct, 0) >= %s")
        params.append(roi_min)
    if somente_com_avaliacao:
        conditions.append("avaliacao_numero_bem IS NOT NULL")
    if busca:
        campo_exato = {"cidade": "cidade", "bairro": "bairro", "tipo": "tipo_imovel"}.get(busca_campo)
        termo = _normalizar_busca_prospeccao(busca)
        if campo_exato:
            conditions.append(f"{_expressao_busca_prospeccao(campo_exato)} = %s")
            params.append(termo)
        else:
            campo_busca = _expressao_busca_prospeccao("CONCAT_WS(' ', cidade, bairro, numero_bem, tipo_imovel, detalhes)")
            conditions.append(f"{campo_busca} LIKE %s ESCAPE '\\'")
            termo = termo.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            params.append(f"%{termo}%")
    if lance_min is not None:
        conditions.append("melhor_lance >= %s")
        params.append(lance_min)
    if lance_max is not None:
        conditions.append("melhor_lance <= %s")
        params.append(lance_max)
    if avaliados is not None:
        conditions.append("avaliado = %s")
        params.append(avaliados)

    # A contagem de ausentes usa os mesmos filtros antes de aplicar a presença.
    filtro_presenca = {
        "presentes": "presente_ultima_captura IS DISTINCT FROM FALSE",
        "ausentes": "presente_ultima_captura IS FALSE",
    }.get(presenca)
    filtros_lista = [*conditions, filtro_presenca] if filtro_presenca else conditions
    where_clause = " WHERE " + " AND ".join(filtros_lista) if filtros_lista else ""
    contar_avaliados_ocultos = avaliados is True and presenca == "presentes"

    order_map = {
        "codigo": "numero_bem",
        "cidade": "cidade",
        "uf": "uf",
        "modalidade": "tipo_venda",
        "valor": "valor_minimo",
        "valor_minimo": "valor_minimo",
        "ultima_disputa": "ultima_disputa",
        "coletado_em": "coletado_em",
        "score_total": "score_total",
        "retorno_pct": "retorno_pct",
    }
    order_col = order_map.get(order_by, "coletado_em")
    if oportunidade and order_by in {"valor", "valor_minimo", "ultima_disputa"}:
        order_col = "melhor_data" if order_by == "ultima_disputa" else "melhor_lance"
    direction = "ASC" if (order_dir or "").lower() == "asc" else "DESC"

    filtros_base = " WHERE " + " AND ".join(conditions) if contar_avaliados_ocultos else where_clause
    filtro_pagina = f"WHERE {filtro_presenca}" if contar_avaliados_ocultos else ""
    colunas_contagem = (
        "COUNT(*) FILTER (WHERE presente_ultima_captura IS DISTINCT FROM FALSE), "
        "COUNT(*) FILTER (WHERE presente_ultima_captura IS FALSE)"
        if contar_avaliados_ocultos else "COUNT(*), 0"
    )
    # Contagem e página passam pelo mesmo recorte e pelo mesmo snapshot.
    query = f"""
        {base_cte}, filtrados AS MATERIALIZED (
            SELECT numero_bem, avaliado, melhor_lance, melhor_data, presente_ultima_captura,
                   {order_col} AS chave_ordenacao
            FROM base {filtros_base}
        ), contagem(total, avaliados_ocultos) AS (
            SELECT {colunas_contagem} FROM filtrados
        ), pagina AS MATERIALIZED (
            SELECT numero_bem, avaliado, melhor_lance, melhor_data,
                   row_number() OVER (ORDER BY chave_ordenacao {direction} NULLS LAST, numero_bem) AS posicao
            FROM filtrados {filtro_pagina}
            ORDER BY chave_ordenacao {direction} NULLS LAST, numero_bem LIMIT %s OFFSET %s
        ), detalhes AS ({detalhes_sql})
        SELECT contagem.*, detalhes.*
        FROM contagem LEFT JOIN detalhes ON TRUE
        ORDER BY detalhes.posicao
    """
    conexao_ms = consulta_ms = 0
    for tentativa in range(2):
        antes_conexao = time.perf_counter()
        conn = None
        descartar = False
        try:
            conn, cur = conectar(autocommit=True)
            antes_sql = time.perf_counter()
            conexao_ms += (antes_sql - antes_conexao) * 1000
            cur.execute(query, params + [limit, offset])
            linhas = cur.fetchall()
        except (InterfaceError, OperationalError) as erro:
            codigo = erro.pgcode
            descartar = not codigo or codigo.startswith("08") or codigo == "57P01"
            if not descartar or tentativa:
                raise
            if conn is None:
                conexao_ms += (time.perf_counter() - antes_conexao) * 1000
        else:
            break
        finally:
            if conn is not None:
                consulta_ms += (time.perf_counter() - antes_sql) * 1000
                if descartar:
                    conn.close(discard=True)
                else:
                    conn.close()
    apos_sql = time.perf_counter()
    total = linhas[0]["total"]
    ocultos = linhas[0]["avaliados_ocultos"]
    rows = [row for row in linhas if row["numero_bem"] is not None]

    result = []
    for row in rows:
        valor_minimo = float(row["valor_minimo"]) if row["valor_minimo"] is not None else None
        ultima_disputa = row["ultima_disputa"].isoformat() if row["ultima_disputa"] is not None else None
        fotos = _normalizar_lista_fotos_valores(
            row.get("foto_rel_url"),
            row.get("fotos_rel"),
            _normalizar_lista_fotos_prospeccao(row.get("raw_payload")),
        )
        avaliacao = _build_avaliacao_dict(row)
        tem_analise = row.get("analise_numero_bem") is not None
        analise_inputs = {
            "valor_base_operacao": float(row["valor_base_operacao"]) if row["valor_base_operacao"] is not None else None,
            "tempo_operacao_meses": row["tempo_operacao_meses"],
            "valor_maximo_lance": float(row["valor_maximo_lance"]) if row["valor_maximo_lance"] is not None else valor_minimo,
            "percentual_financiamento": float(row["percentual_financiamento"]) if row["percentual_financiamento"] is not None else None,
            "prestacao_mensal_financiamento": float(row["prestacao_mensal_financiamento"]) if row["prestacao_mensal_financiamento"] is not None else None,
            "valor_estimado_venda": float(row["valor_estimado_venda"]) if row["valor_estimado_venda"] is not None else None,
            "reforma": float(row["reforma"]) if row["reforma"] is not None else None,
            "condominio_atraso": float(row["condominio_atraso"]) if row["condominio_atraso"] is not None else None,
            "iptu_atraso": float(row["iptu_atraso"]) if row["iptu_atraso"] is not None else None,
            "desocupacao": float(row["desocupacao"]) if row["desocupacao"] is not None else None,
            "itbi_percentual": float(row["itbi_percentual"]) if row["itbi_percentual"] is not None else None,
            "itbi_valor": float(row["itbi_valor"]) if row["itbi_valor"] is not None else None,
            "documentacao": float(row["documentacao"]) if row["documentacao"] is not None else None,
            "manutencao_agua_mensal": float(row["manutencao_agua_mensal"]) if row["manutencao_agua_mensal"] is not None else None,
            "manutencao_luz_mensal": float(row["manutencao_luz_mensal"]) if row["manutencao_luz_mensal"] is not None else None,
            "manutencao_condominio_mensal": float(row["manutencao_condominio_mensal"]) if row["manutencao_condominio_mensal"] is not None else None,
            "manutencao_iptu_mensal": float(row["manutencao_iptu_mensal"]) if row["manutencao_iptu_mensal"] is not None else None,
            "comissao_leiloeiro_percentual": float(row["comissao_leiloeiro_percentual"]) if row["comissao_leiloeiro_percentual"] is not None else None,
            "comissao_leiloeiro_valor": float(row["comissao_leiloeiro_valor"]) if row["comissao_leiloeiro_valor"] is not None else None,
            "comissao_corretor_percentual": float(row["comissao_corretor_percentual"]) if row["comissao_corretor_percentual"] is not None else None,
            "comissao_corretor_valor": float(row["comissao_corretor_valor"]) if row["comissao_corretor_valor"] is not None else None,
            "ganho_capital_percentual": float(row["ganho_capital_percentual"]) if row["ganho_capital_percentual"] is not None else None,
            "ganho_capital_valor": float(row["ganho_capital_valor"]) if row["ganho_capital_valor"] is not None else None,
        }
        calculos_analise = calcular_analise_prospeccao(analise_inputs) if tem_analise else None
        result.append({
            "numero_bem": row["numero_bem"],
            "melhor_lance": float(row["melhor_lance"]) if row.get("melhor_lance") is not None else None,
            "melhor_data": _iso_or_none(row.get("melhor_data")),
            "avaliado": bool(row.get("avaliado")),
            "analise_solicitada": bool(row.get("analise_solicitada")),
            **_contexto_oferta_resposta(row),
            "coletado_em": row["coletado_em"].isoformat() if row["coletado_em"] else None,
            "tipo_venda": row["tipo_venda"],
            "tipo_imovel": row["tipo_imovel"],
            "uf": row["uf"],
            "cidade": row["cidade"],
            "bairro": row["bairro"],
            "endereco": row["endereco"],
            "valor_venda": float(row["valor_venda"]) if row["valor_venda"] is not None else None,
            "valor_avaliacao": float(row["valor_avaliacao"]) if row["valor_avaliacao"] is not None else None,
            "desconto": float(row["desconto"]) if row["desconto"] is not None else None,
            "detalhes": row["detalhes"],
            "disponivel": row["disponivel"],
            "financia": row["financia"],
            "valor_leilao_1": float(row["valor_leilao_1"]) if row["valor_leilao_1"] is not None else None,
            "valor_leilao_2": float(row["valor_leilao_2"]) if row["valor_leilao_2"] is not None else None,
            "data_leilao_1": row["data_leilao_1"].isoformat() if row["data_leilao_1"] else None,
            "data_leilao_2": row["data_leilao_2"].isoformat() if row["data_leilao_2"] else None,
            "data_licitacao_aberta": row["data_licitacao_aberta"].isoformat() if row["data_licitacao_aberta"] else None,
            "data_hora_encerramento": row["data_hora_encerramento"].isoformat() if row["data_hora_encerramento"] else None,
            "lance_atual": float(row["lance_atual"]) if row["lance_atual"] is not None else None,
            "link_consulta": row["link_consulta"],
            "link_google_maps": row.get("link_google_maps"),
            "fonte": row["fonte"],
            "valor_minimo": valor_minimo,
            "ultima_disputa": ultima_disputa,
            "foto_url": fotos[0] if fotos else None,
            "fotos": fotos,
            "avaliacao": avaliacao,
            "analise_salva": tem_analise,
            "analise_ia_salva": row.get("ai_analise_numero_bem") is not None,
            "roi_esperado_percentual": calculos_analise["roi_esperado_percentual"] if calculos_analise else None,
            "lucro_esperado_valor": calculos_analise["lucro_esperado_valor"] if calculos_analise else None,
            "capital_investido_estimado": calculos_analise["capital_investido_estimado"] if calculos_analise else None,
        })
    if diagnostico is not None:
        diagnostico.update(
            schema_ms=round((apos_schema - inicio) * 1000, 1),
            conexao_ms=round(conexao_ms, 1),
            consulta_ms=round(consulta_ms, 1),
            reconexoes=tentativa,
            montagem_ms=round((time.perf_counter() - apos_sql) * 1000, 1),
        )
    return {"total": total, "avaliados_ocultos": ocultos, "data": result}


def listar_prospeccoes_selecionados(
    status=None,
    uf=None,
    viewer_user_id=None,
    viewer_role=None,
    related_user_id=None,
    incluir_inativos=False,
):
    _garantir_colunas_prospeccao_autoria()
    _garantir_tabela_prospeccao_observacoes()
    _garantir_tabela_prospeccao_analise()
    _garantir_tabela_prospeccao_responsaveis()
    _garantir_tabela_ai_analise()
    conn, cur = conectar()
    base_query = f"""
        SELECT
            s.numero_bem,
            to_jsonb(ctx) AS contexto_oferta,
            {_ultimo_visto_sql("ctx")} AS ultimo_visto_em,
            prospeccao_motivos_revisao(to_jsonb(ctx), {PROSPECCAO_AVALIACAO_VALIDADE_DIAS}) AS motivos_revisao,
            s.status,
            s.valor_maximo,
            s.prioridade,
            s.observacoes,
            s.created_by,
            COALESCE(NULLIF(u.name, ''), NULLIF(s.created_by_name, ''), u.email) AS created_by_name,
            COALESCE(s.ativo, TRUE) AS ativo,
            s.inativado_em,
            s.inativado_por,
            COALESCE(NULLIF(u_inativador.name, ''), NULLIF(s.inativado_por_name, ''), u_inativador.email) AS inativado_por_name,
            v.cidade,
            v.uf,
            v.bairro,
            v.endereco,
            v.valor_venda,
            v.valor_avaliacao,
            v.valor_leilao_1,
            v.valor_leilao_2,
            v.link_consulta,
            v.fonte,
            v.tipo_venda,
            v.tipo_imovel,
            v.disponivel,
            v.detalhes,
            v.desconto,
            v.data_leilao_1,
            v.data_leilao_2,
            v.data_licitacao_aberta,
            v.data_hora_encerramento,
            fotos_rel.foto_url AS foto_url,
            fotos_rel.fotos AS fotos,
            av.numero_bem AS avaliacao_numero_bem,
            av.preco_m2_regiao,
            av.fonte_pesquisa,
            av.valor_estimado_venda AS avaliacao_valor_estimado_venda,
            av.custo_aquisicao_est,
            av.custo_reforma_est,
            av.custo_desocupacao_est,
            av.lucro_estimado,
            av.retorno_pct,
            av.score_total,
            av.score_desconto,
            av.score_liquidez,
            av.score_risco,
            av.score_regiao,
            av.resumo_ia,
            av.pesquisado_em,
            a.numero_bem AS analise_numero_bem,
            ai_a.numero_bem AS ai_analise_numero_bem,
            a.link_google_maps,
            a.valor_base_operacao,
            a.tempo_operacao_meses,
            a.valor_maximo_lance,
            a.percentual_financiamento,
            a.prestacao_mensal_financiamento,
            a.valor_estimado_venda,
            a.reforma,
            a.condominio_atraso,
            a.iptu_atraso,
            a.desocupacao,
            a.itbi_percentual,
            a.itbi_valor,
            a.documentacao,
            a.manutencao_agua_mensal,
            a.manutencao_luz_mensal,
            a.manutencao_condominio_mensal,
            a.manutencao_iptu_mensal,
            a.comissao_leiloeiro_percentual,
            a.comissao_leiloeiro_valor,
            a.comissao_corretor_percentual,
            a.comissao_corretor_valor,
            a.ganho_capital_percentual,
            a.ganho_capital_valor,
            ctx.data_recomendada AS data_leilao
        FROM imoveis_selecionados s
        LEFT JOIN LATERAL (
            SELECT contexto.* FROM vw_prospeccoes_contexto contexto
            WHERE contexto.numero_bem = s.numero_bem
            OFFSET 0
        ) ctx ON TRUE
        LEFT JOIN users u
            ON u.id = s.created_by
        LEFT JOIN users u_inativador
            ON u_inativador.id = s.inativado_por
        LEFT JOIN imoveis_selecionados_analise a
            ON a.numero_bem = s.numero_bem
        LEFT JOIN imoveis_selecionados_ai_analise ai_a
            ON ai_a.numero_bem = s.numero_bem
        LEFT JOIN avaliacoes av
            ON av.numero_bem = s.numero_bem
        LEFT JOIN LATERAL (SELECT ctx.*) v ON TRUE
        LEFT JOIN LATERAL (
            SELECT
                (array_agg(f.url ORDER BY COALESCE(f.ordem, 999999), f.url))[1] AS foto_url,
                array_agg(f.url ORDER BY COALESCE(f.ordem, 999999), f.url) AS fotos
            FROM imoveis_fotos f
            WHERE f.numero_bem = s.numero_bem
        ) fotos_rel ON TRUE
    """
    conditions = []
    params = []

    if not incluir_inativos:
        conditions.append("COALESCE(s.ativo, TRUE) = TRUE")

    if status:
        conditions.append("LOWER(s.status) = LOWER(%s)")
        params.append(status)
    if uf:
        conditions.append("LOWER(v.uf) = LOWER(%s)")
        params.append(uf)
    if viewer_role != "admin":
        if viewer_user_id is None:
            conn.close()
            return []
        conditions.append(
            """
            (
                s.created_by = %s
                OR EXISTS (
                    SELECT 1
                    FROM imoveis_selecionados_responsaveis r_view
                    WHERE r_view.numero_bem = s.numero_bem
                      AND r_view.user_id = %s
                )
            )
            """
        )
        params.extend([viewer_user_id, viewer_user_id])
    elif related_user_id is not None:
        conditions.append(
            """
            (
                s.created_by = %s
                OR EXISTS (
                    SELECT 1
                    FROM imoveis_selecionados_responsaveis r_related
                    WHERE r_related.numero_bem = s.numero_bem
                      AND r_related.user_id = %s
                )
            )
            """
        )
        params.extend([related_user_id, related_user_id])

    if conditions:
        base_query += " WHERE " + " AND ".join(conditions)

    base_query += " ORDER BY s.updated_at DESC NULLS LAST, s.created_at DESC NULLS LAST"

    cur.execute(base_query, params)
    rows = cur.fetchall()

    numeros_bem = [row[0] for row in rows if row[0]]
    historico_por_imovel = {}
    responsaveis_por_imovel = {}
    if numeros_bem:
        cur.execute(
            """
            SELECT
                o.numero_bem,
                o.observacao,
                o.created_by,
                COALESCE(NULLIF(u.name, ''), NULLIF(o.created_by_name, ''), u.email) AS created_by_name,
                o.created_at
            FROM imoveis_selecionados_observacoes
            o
            LEFT JOIN users u
                ON u.id = o.created_by
            WHERE numero_bem = ANY(%s)
            ORDER BY created_at DESC
            """,
            (numeros_bem,),
        )
        for numero_bem, observacao, created_by, created_by_name, created_at in cur.fetchall():
            historico_por_imovel.setdefault(numero_bem, []).append({
                "observacao": observacao,
                "created_by": created_by,
                "created_by_name": created_by_name,
                "created_at": created_at.isoformat() if created_at else None,
            })
        cur.execute(
            """
            SELECT
                r.numero_bem,
                r.user_id,
                COALESCE(NULLIF(u.name, ''), u.email) AS user_name,
                u.email,
                u.role
            FROM imoveis_selecionados_responsaveis r
            JOIN users u
              ON u.id = r.user_id
            WHERE r.numero_bem = ANY(%s)
              AND COALESCE(u.is_active, TRUE) = TRUE
            ORDER BY COALESCE(NULLIF(u.name, ''), u.email), u.email
            """,
            (numeros_bem,),
        )
        for numero_bem, user_id, user_name, email, role in cur.fetchall():
            responsaveis_por_imovel.setdefault(numero_bem, []).append({
                "id": user_id,
                "name": user_name,
                "email": email,
                "role": role,
            })
    conn.close()

    result = []
    for row in rows:
        tem_analise = row["analise_numero_bem"] is not None
        analise_inputs = {
            "valor_base_operacao": float(row["valor_base_operacao"]) if row["valor_base_operacao"] is not None else None,
            "tempo_operacao_meses": row["tempo_operacao_meses"],
            "valor_maximo_lance": float(row["valor_maximo_lance"]) if row["valor_maximo_lance"] is not None else (float(row["valor_maximo"]) if row["valor_maximo"] is not None else 0.0),
            "percentual_financiamento": float(row["percentual_financiamento"]) if row["percentual_financiamento"] is not None else None,
            "prestacao_mensal_financiamento": float(row["prestacao_mensal_financiamento"]) if row["prestacao_mensal_financiamento"] is not None else None,
            "valor_estimado_venda": float(row["valor_estimado_venda"]) if row["valor_estimado_venda"] is not None else None,
            "reforma": float(row["reforma"]) if row["reforma"] is not None else None,
            "condominio_atraso": float(row["condominio_atraso"]) if row["condominio_atraso"] is not None else None,
            "iptu_atraso": float(row["iptu_atraso"]) if row["iptu_atraso"] is not None else None,
            "desocupacao": float(row["desocupacao"]) if row["desocupacao"] is not None else None,
            "itbi_percentual": float(row["itbi_percentual"]) if row["itbi_percentual"] is not None else None,
            "itbi_valor": float(row["itbi_valor"]) if row["itbi_valor"] is not None else None,
            "documentacao": float(row["documentacao"]) if row["documentacao"] is not None else None,
            "manutencao_agua_mensal": float(row["manutencao_agua_mensal"]) if row["manutencao_agua_mensal"] is not None else None,
            "manutencao_luz_mensal": float(row["manutencao_luz_mensal"]) if row["manutencao_luz_mensal"] is not None else None,
            "manutencao_condominio_mensal": float(row["manutencao_condominio_mensal"]) if row["manutencao_condominio_mensal"] is not None else None,
            "manutencao_iptu_mensal": float(row["manutencao_iptu_mensal"]) if row["manutencao_iptu_mensal"] is not None else None,
            "comissao_leiloeiro_percentual": float(row["comissao_leiloeiro_percentual"]) if row["comissao_leiloeiro_percentual"] is not None else None,
            "comissao_leiloeiro_valor": float(row["comissao_leiloeiro_valor"]) if row["comissao_leiloeiro_valor"] is not None else None,
            "comissao_corretor_percentual": float(row["comissao_corretor_percentual"]) if row["comissao_corretor_percentual"] is not None else None,
            "comissao_corretor_valor": float(row["comissao_corretor_valor"]) if row["comissao_corretor_valor"] is not None else None,
            "ganho_capital_percentual": float(row["ganho_capital_percentual"]) if row["ganho_capital_percentual"] is not None else None,
            "ganho_capital_valor": float(row["ganho_capital_valor"]) if row["ganho_capital_valor"] is not None else None,
        }
        calculos_analise = calcular_analise_prospeccao(analise_inputs) if tem_analise else None
        avaliacao = _build_avaliacao_dict(row)

        result.append({
            **_contexto_oferta_resposta(row),
            "foto_url": row["foto_url"],
            "fotos": _normalizar_lista_fotos_valores(row["foto_url"], row["fotos"]),
            "numero_bem": row["numero_bem"],
            "status": row["status"],
            "valor_maximo": float(row["valor_maximo"]) if row["valor_maximo"] is not None else None,
            "prioridade": row["prioridade"],
            "observacoes": row["observacoes"],
            "observacoes_historico": historico_por_imovel.get(row["numero_bem"], []),
            "created_by": row["created_by"],
            "created_by_name": row["created_by_name"],
            "ativo": row["ativo"],
            "inativado_em": row["inativado_em"].isoformat() if row["inativado_em"] else None,
            "inativado_por": row["inativado_por"],
            "inativado_por_name": row["inativado_por_name"],
            "responsaveis": responsaveis_por_imovel.get(row["numero_bem"], []),
            "cidade": row["cidade"],
            "uf": row["uf"],
            "bairro": row["bairro"],
            "endereco": row["endereco"],
            "valor_venda": float(row["valor_venda"]) if row["valor_venda"] is not None else None,
            "valor_avaliacao": float(row["valor_avaliacao"]) if row["valor_avaliacao"] is not None else None,
            "valor_leilao_1": float(row["valor_leilao_1"]) if row["valor_leilao_1"] is not None else None,
            "valor_leilao_2": float(row["valor_leilao_2"]) if row["valor_leilao_2"] is not None else None,
            "link_consulta": row["link_consulta"],
            "link_google_maps": row["link_google_maps"],
            "fonte": row["fonte"],
            "tipo_venda": row["tipo_venda"],
            "tipo_imovel": row["tipo_imovel"],
            "disponivel": row["disponivel"],
            "detalhes": row["detalhes"],
            "desconto": _float_or_none(row["desconto"]),
            "data_leilao_1": _iso_or_none(row["data_leilao_1"]),
            "data_leilao_2": _iso_or_none(row["data_leilao_2"]),
            "data_licitacao_aberta": _iso_or_none(row["data_licitacao_aberta"]),
            "data_hora_encerramento": _iso_or_none(row["data_hora_encerramento"]),
            "data_leilao": row["data_leilao"].isoformat() if row["data_leilao"] else None,
            "analise_salva": tem_analise,
            "analise_ia_salva": row["ai_analise_numero_bem"] is not None,
            "roi_esperado_percentual": calculos_analise["roi_esperado_percentual"] if calculos_analise else None,
            "lucro_esperado_valor": calculos_analise["lucro_esperado_valor"] if calculos_analise else None,
            "avaliacao": avaliacao,
        })
    return result


def _round_money(value):
    return round(_to_float(value), 2)


def _round_percent(value):
    return round(_to_float(value), 4)


def _coerce_nullable_money(value):
    if value in (None, ""):
        return None
    return _round_money(value)


def _coerce_nullable_percent(value):
    if value in (None, ""):
        return None
    return _round_percent(value)


def _coerce_tempo_operacao(value):
    try:
        inteiro = int(value)
    except (TypeError, ValueError):
        return 12
    return max(1, inteiro)


def _resolver_percentual_valor(base, percentual, valor):
    base_val = _to_float(base)
    percentual_val = _coerce_nullable_percent(percentual)
    valor_val = _coerce_nullable_money(valor)

    if valor_val is None and percentual_val is None:
        return 0.0, 0.0

    if valor_val is not None:
        percentual_calc = ((valor_val / base_val) * 100) if base_val > 0 else 0.0
        return _round_percent(percentual_calc), _round_money(valor_val)

    valor_calc = base_val * ((_to_float(percentual_val)) / 100)
    return _round_percent(percentual_val), _round_money(valor_calc)


def calcular_analise_prospeccao(dados):
    valor_maximo_lance = _round_money(dados.get("valor_maximo_lance"))
    valor_base_operacao = _coerce_nullable_money(dados.get("valor_base_operacao"))
    if valor_base_operacao is None:
        valor_base_operacao = valor_maximo_lance

    tempo_operacao_meses = _coerce_tempo_operacao(dados.get("tempo_operacao_meses"))
    percentual_financiamento = _round_percent(dados.get("percentual_financiamento"))
    prestacao_mensal_financiamento = _round_money(dados.get("prestacao_mensal_financiamento"))
    valor_estimado_venda = _coerce_nullable_money(dados.get("valor_estimado_venda"))
    venda_estimada_pendente = (
        valor_estimado_venda is None or valor_estimado_venda <= 0
    )
    if venda_estimada_pendente:
        valor_estimado_venda = None
    venda_para_calculo = valor_estimado_venda or 0.0

    reforma = _round_money(dados.get("reforma"))
    condominio_atraso = _round_money(dados.get("condominio_atraso"))
    iptu_atraso = _round_money(dados.get("iptu_atraso"))
    desocupacao = _round_money(dados.get("desocupacao"))
    documentacao = _round_money(dados.get("documentacao"))

    manutencao_agua_mensal = _round_money(dados.get("manutencao_agua_mensal"))
    manutencao_luz_mensal = _round_money(dados.get("manutencao_luz_mensal"))
    manutencao_condominio_mensal = _round_money(dados.get("manutencao_condominio_mensal"))
    manutencao_iptu_mensal = _round_money(dados.get("manutencao_iptu_mensal"))

    itbi_base_calculo = _coerce_nullable_money(dados.get("itbi_base_calculo"))
    outros_custos = dados.get("outros_custos") or []
    outros_custos_total = sum(_round_money(item["valor"]) for item in outros_custos)
    itbi_percentual, itbi_valor = _resolver_percentual_valor(
        valor_base_operacao if itbi_base_calculo is None else itbi_base_calculo,
        dados.get("itbi_percentual"),
        dados.get("itbi_valor"),
    )

    comissao_leiloeiro_percentual, comissao_leiloeiro_valor = _resolver_percentual_valor(
        valor_maximo_lance,
        dados.get("comissao_leiloeiro_percentual"),
        dados.get("comissao_leiloeiro_valor"),
    )

    comissao_corretor_percentual, comissao_corretor_valor = _resolver_percentual_valor(
        valor_estimado_venda,
        dados.get("comissao_corretor_percentual"),
        dados.get("comissao_corretor_valor"),
    )

    despesas_unicas = _round_money(
        reforma + condominio_atraso + iptu_atraso + desocupacao + documentacao + itbi_valor + outros_custos_total
    )
    despesa_mensal_operacional = _round_money(
        manutencao_agua_mensal +
        manutencao_luz_mensal +
        manutencao_condominio_mensal +
        manutencao_iptu_mensal
    )
    custo_financiamento_projetado = _round_money(prestacao_mensal_financiamento * tempo_operacao_meses)
    despesa_mensal_total = _round_money(
        despesa_mensal_operacional + prestacao_mensal_financiamento
    )
    despesas_mensais_projetadas = _round_money(despesa_mensal_total * tempo_operacao_meses)

    valor_financiado = _round_money(valor_maximo_lance * (percentual_financiamento / 100))
    desembolso_aquisicao = _round_money(
        valor_maximo_lance - valor_financiado + comissao_leiloeiro_valor
    )

    custo_total_imovel = _round_money(
        valor_financiado +
        desembolso_aquisicao +
        despesas_unicas +
        despesas_mensais_projetadas
    )
    capital_investido_estimado = _round_money(
        desembolso_aquisicao +
        despesas_unicas +
        despesas_mensais_projetadas
    )

    base_ganho_capital = _round_money(max(
        (venda_para_calculo - comissao_corretor_valor) - custo_total_imovel,
        0.0,
    ))
    ganho_capital_percentual, ganho_capital_valor = _resolver_percentual_valor(
        base_ganho_capital,
        dados.get("ganho_capital_percentual"),
        dados.get("ganho_capital_valor"),
    )

    lucro_esperado_valor = _round_money(
        venda_para_calculo -
        comissao_corretor_valor -
        ganho_capital_valor -
        custo_total_imovel
    )
    roi_esperado_percentual = _round_percent(
        (lucro_esperado_valor / capital_investido_estimado) * 100
        if capital_investido_estimado > 0 else 0.0
    )

    return {
        "link_google_maps": (dados.get("link_google_maps") or "").strip() or None,
        "valor_base_operacao": valor_base_operacao,
        "tempo_operacao_meses": tempo_operacao_meses,
        "valor_maximo_lance": valor_maximo_lance,
        "percentual_financiamento": percentual_financiamento,
        "prestacao_mensal_financiamento": prestacao_mensal_financiamento,
        "valor_estimado_venda": valor_estimado_venda,
        "venda_estimada_pendente": venda_estimada_pendente,
        "reforma": reforma,
        "condominio_atraso": condominio_atraso,
        "iptu_atraso": iptu_atraso,
        "desocupacao": desocupacao,
        "itbi_percentual": itbi_percentual,
        "itbi_valor": itbi_valor,
        "itbi_base_calculo": itbi_base_calculo,
        "outros_custos": outros_custos,
        "documentacao": documentacao,
        "manutencao_agua_mensal": manutencao_agua_mensal,
        "manutencao_luz_mensal": manutencao_luz_mensal,
        "manutencao_condominio_mensal": manutencao_condominio_mensal,
        "manutencao_iptu_mensal": manutencao_iptu_mensal,
        "comissao_leiloeiro_percentual": comissao_leiloeiro_percentual,
        "comissao_leiloeiro_valor": comissao_leiloeiro_valor,
        "comissao_corretor_percentual": comissao_corretor_percentual,
        "comissao_corretor_valor": comissao_corretor_valor,
        "ganho_capital_percentual": ganho_capital_percentual,
        "ganho_capital_valor": ganho_capital_valor,
        "despesas_unicas": despesas_unicas,
        "despesa_mensal_operacional": despesa_mensal_operacional,
        "despesa_mensal_total": despesa_mensal_total,
        "despesas_mensais_projetadas": despesas_mensais_projetadas,
        "custo_financiamento_projetado": custo_financiamento_projetado,
        "valor_financiado": valor_financiado,
        "desembolso_aquisicao": desembolso_aquisicao,
        "custo_total_imovel": custo_total_imovel,
        "capital_investido_estimado": capital_investido_estimado,
        "base_ganho_capital": None if venda_estimada_pendente else base_ganho_capital,
        "despesas_pos_venda": (
            None if venda_estimada_pendente
            else _round_money(comissao_corretor_valor + ganho_capital_valor)
        ),
        "lucro_esperado_valor": None if venda_estimada_pendente else lucro_esperado_valor,
        "roi_esperado_percentual": None if venda_estimada_pendente else roi_esperado_percentual,
        "roi_esperado_valor": None if venda_estimada_pendente else lucro_esperado_valor,
    }


def obter_avaliacao_automatica_prospeccao(numero_bem):
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT
                v.numero_bem,
                v.tipo_imovel,
                v.tipo_venda,
                v.uf,
                v.cidade,
                v.bairro,
                v.endereco,
                v.valor_venda,
                v.valor_avaliacao,
                v.desconto,
                v.financia,
                v.disponivel,
                v.detalhes,
                v.area_m2,
                v.quartos,
                v.vagas,
                v.link_consulta,
                v.coletado_em,
                fotos_rel.foto_url,
                fotos_rel.fotos,
                av.numero_bem AS avaliacao_numero_bem,
                av.preco_m2_regiao,
                av.fonte_pesquisa,
                av.valor_estimado_venda AS avaliacao_valor_estimado_venda,
                av.custo_aquisicao_est,
                av.custo_reforma_est,
                av.custo_desocupacao_est,
                av.lucro_estimado,
                av.retorno_pct,
                av.score_total,
                av.score_desconto,
                av.score_liquidez,
                av.score_risco,
                av.score_regiao,
                av.resumo_ia,
                av.pesquisado_em
            FROM vw_imoveis_prospeccao_latest v
            LEFT JOIN avaliacoes av
                ON av.numero_bem = v.numero_bem
            LEFT JOIN LATERAL (
                SELECT
                    (array_agg(f.url ORDER BY COALESCE(f.ordem, 999999), f.url))[1] AS foto_url,
                    array_agg(f.url ORDER BY COALESCE(f.ordem, 999999), f.url) AS fotos
                FROM imoveis_fotos f
                WHERE f.numero_bem = v.numero_bem
            ) fotos_rel ON TRUE
            WHERE v.numero_bem = %s
            LIMIT 1
            """,
            (numero_bem,),
        )
        row = cur.fetchone()
        if not row:
            return None

        cur.execute(
            """
            SELECT
                id,
                numero_bem,
                titulo,
                preco,
                area_m2,
                quartos,
                url,
                fonte,
                cidade,
                uf,
                coletado_em
            FROM comparaveis
            WHERE numero_bem = %s
            ORDER BY preco ASC NULLS LAST, id ASC
            """,
            (numero_bem,),
        )
        comparaveis = []
        for item in cur.fetchall():
            preco = _float_or_none(item["preco"])
            area_m2 = _float_or_none(item["area_m2"])
            comparaveis.append({
                "id": item["id"],
                "numero_bem": item["numero_bem"],
                "titulo": item["titulo"],
                "preco": preco,
                "area_m2": area_m2,
                "preco_m2": round(preco / area_m2, 2) if preco and area_m2 else None,
                "quartos": item["quartos"],
                "url": item["url"],
                "fonte": item["fonte"],
                "cidade": item["cidade"],
                "uf": item["uf"],
                "coletado_em": _iso_or_none(item["coletado_em"]),
            })

        fotos = _normalizar_lista_fotos_valores(row.get("foto_url"), row.get("fotos"))
        return {
            "imovel": {
                "numero_bem": row["numero_bem"],
                "tipo_imovel": row["tipo_imovel"],
                "tipo_venda": row["tipo_venda"],
                "uf": row["uf"],
                "cidade": row["cidade"],
                "bairro": row["bairro"],
                "endereco": row["endereco"],
                "valor_venda": _float_or_none(row["valor_venda"]),
                "valor_avaliacao": _float_or_none(row["valor_avaliacao"]),
                "desconto": _float_or_none(row["desconto"]),
                "financia": row["financia"],
                "disponivel": row["disponivel"],
                "detalhes": row["detalhes"],
                "area_m2": _float_or_none(row["area_m2"]),
                "quartos": row["quartos"],
                "vagas": row["vagas"],
                "link_consulta": row["link_consulta"],
                "coletado_em": _iso_or_none(row["coletado_em"]),
                "foto_url": fotos[0] if fotos else None,
                "fotos": fotos,
            },
            "avaliacao": _build_avaliacao_dict(row),
            "comparaveis": comparaveis,
        }
    finally:
        conn.close()


def obter_enriquecimento_prospeccao(numero_bem):
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT
                av.numero_bem AS avaliacao_numero_bem,
                av.preco_m2_regiao,
                av.fonte_pesquisa,
                av.valor_estimado_venda AS avaliacao_valor_estimado_venda,
                av.custo_aquisicao_est,
                av.custo_reforma_est,
                av.custo_desocupacao_est,
                av.lucro_estimado,
                av.retorno_pct,
                av.score_total,
                av.score_desconto,
                av.score_liquidez,
                av.score_risco,
                av.score_regiao,
                av.resumo_ia,
                av.pesquisado_em
            FROM vw_imoveis_prospeccao_latest v
            LEFT JOIN avaliacoes av
                ON av.numero_bem = v.numero_bem
            WHERE v.numero_bem = %s
            LIMIT 1
            """,
            (numero_bem,),
        )
        avaliacao_row = cur.fetchone()

        cur.execute(
            """
            SELECT
                id,
                numero_bem,
                titulo,
                preco,
                area_m2,
                quartos,
                bairro,
                fonte,
                url,
                coletado_em
            FROM comparaveis
            WHERE numero_bem = %s
            ORDER BY preco ASC NULLS LAST, id ASC
            """,
            (numero_bem,),
        )
        comparaveis = []
        for item in cur.fetchall():
            preco = _float_or_none(item["preco"])
            area_m2 = _float_or_none(item["area_m2"])
            comparaveis.append({
                "id": str(item["id"]),
                "numero_bem": item["numero_bem"],
                "titulo": item["titulo"],
                "preco": preco,
                "area_m2": area_m2,
                "preco_m2": round(preco / area_m2, 2) if preco and area_m2 else None,
                "quartos": item["quartos"],
                "bairro": item["bairro"],
                "fonte": item["fonte"],
                "url": item["url"],
                "coletado_em": _iso_or_none(item["coletado_em"]),
            })

        cur.execute(
            """
            SELECT
                id,
                numero_bem,
                titulo,
                aluguel_mensal,
                area_m2,
                quartos,
                vagas,
                bairro,
                fonte,
                url,
                pesquisado_em
            FROM alugueis_comparaveis
            WHERE numero_bem = %s
            ORDER BY aluguel_mensal ASC NULLS LAST, id ASC
            """,
            (numero_bem,),
        )
        alugueis = []
        for item in cur.fetchall():
            aluguel_mensal = _float_or_none(item["aluguel_mensal"])
            area_m2 = _float_or_none(item["area_m2"])
            alugueis.append({
                "id": str(item["id"]),
                "numero_bem": item["numero_bem"],
                "titulo": item["titulo"],
                "aluguel_mensal": aluguel_mensal,
                "area_m2": area_m2,
                "quartos": item["quartos"],
                "vagas": item["vagas"],
                "bairro": item["bairro"],
                "fonte": item["fonte"],
                "url": item["url"],
                "aluguel_m2": _float_or_none(item["aluguel_m2"]) or (round(aluguel_mensal / area_m2, 2) if aluguel_mensal and area_m2 else None),
                "pesquisado_em": _iso_or_none(item["pesquisado_em"]),
            })

        cur.execute(
            """
            SELECT
                numero_bem,
                meses_em_leilao,
                vezes_relistado,
                primeira_aparicao_em,
                imoveis_irmaos_em_leilao,
                condominio_tipo,
                classificacao_origem,
                regra_iptu_atrasado,
                regra_condominio_atrasado,
                regra_outros_debitos,
                aceita_financiamento,
                aceita_fgts,
                praca_atual,
                enriquecido_em
            FROM contexto_leilao
            WHERE numero_bem = %s
            LIMIT 1
            """,
            (numero_bem,),
        )
        contexto_row = cur.fetchone()
        contexto_leilao = None
        if contexto_row:
            contexto_leilao = {
                "numero_bem": contexto_row["numero_bem"],
                "meses_em_leilao": contexto_row["meses_em_leilao"],
                "vezes_relistado": contexto_row["vezes_relistado"],
                "primeira_aparicao_em": _iso_or_none(contexto_row["primeira_aparicao_em"]),
                "imoveis_irmaos_em_leilao": contexto_row["imoveis_irmaos_em_leilao"],
                "condominio_tipo": contexto_row["condominio_tipo"],
                "classificacao_origem": contexto_row["classificacao_origem"],
                "regra_iptu_atrasado": contexto_row["regra_iptu_atrasado"],
                "regra_condominio_atrasado": contexto_row["regra_condominio_atrasado"],
                "regra_outros_debitos": contexto_row["regra_outros_debitos"],
                "aceita_financiamento": contexto_row["aceita_financiamento"],
                "aceita_fgts": contexto_row["aceita_fgts"],
                "praca_atual": contexto_row["praca_atual"],
                "enriquecido_em": _iso_or_none(contexto_row["enriquecido_em"]),
            }

        cur.execute(
            """
            SELECT
                numero_bem,
                lat_usado,
                lon_usado,
                geocoding_precisao,
                poi_supermercado,
                poi_farmacia,
                poi_escola,
                poi_banco,
                poi_hospital,
                poi_transporte,
                poi_total,
                ideb_nota,
                ideb_ano,
                risco_alagamento,
                score_poi,
                score_ideb,
                score_alagamento,
                score_bairro,
                enriquecido_em
            FROM bairros_enriquecidos
            WHERE numero_bem = %s
            LIMIT 1
            """,
            (numero_bem,),
        )
        bairro_row = cur.fetchone()
        bairro = None
        if bairro_row:
            bairro = {
                "numero_bem": bairro_row["numero_bem"],
                "lat_usado": _float_or_none(bairro_row["lat_usado"]),
                "lon_usado": _float_or_none(bairro_row["lon_usado"]),
                "geocoding_precisao": bairro_row["geocoding_precisao"],
                "poi_supermercado": bairro_row["poi_supermercado"],
                "poi_farmacia": bairro_row["poi_farmacia"],
                "poi_escola": bairro_row["poi_escola"],
                "poi_banco": bairro_row["poi_banco"],
                "poi_hospital": bairro_row["poi_hospital"],
                "poi_transporte": bairro_row["poi_transporte"],
                "poi_total": bairro_row["poi_total"],
                "ideb_nota": _float_or_none(bairro_row["ideb_nota"]),
                "ideb_ano": bairro_row["ideb_ano"],
                "risco_alagamento": bairro_row["risco_alagamento"],
                "score_poi": bairro_row["score_poi"],
                "score_ideb": bairro_row["score_ideb"],
                "score_alagamento": bairro_row["score_alagamento"],
                "score_bairro": bairro_row["score_bairro"],
                "enriquecido_em": _iso_or_none(bairro_row["enriquecido_em"]),
            }

        cur.execute(
            """
            SELECT id, status, resultado, erro, created_at, updated_at
            FROM ia_jobs
            WHERE numero_bem = %s
              AND tipo = 'enriquecimento'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (numero_bem,),
        )
        job_row = cur.fetchone()
        job = None
        if job_row:
            job = {
                "job_id": str(job_row["id"]),
                "status": job_row["status"],
                "resultado": job_row["resultado"],
                "erro": job_row["erro"],
                "created_at": _iso_or_none(job_row["created_at"]),
                "updated_at": _iso_or_none(job_row["updated_at"]),
            }

        return {
            "avaliacao": _build_avaliacao_dict(avaliacao_row),
            "comparaveis": comparaveis,
            "alugueis_comparaveis": alugueis,
            "contexto_leilao": contexto_leilao,
            "bairro": bairro,
            "job": job,
        }
    finally:
        conn.close()


def salvar_score_regiao_avaliacao(numero_bem, score_regiao):
    score_regiao_int = max(0, min(20, int(score_regiao)))
    conn, cur = conectar()
    try:
        cur.execute(
            """
            UPDATE avaliacoes
               SET score_regiao = %s,
                   score_total = COALESCE(score_desconto, 0) + COALESCE(score_liquidez, 0) + COALESCE(score_risco, 0) + %s
             WHERE numero_bem = %s
         RETURNING
                numero_bem AS avaliacao_numero_bem,
                preco_m2_regiao,
                fonte_pesquisa,
                valor_estimado_venda AS avaliacao_valor_estimado_venda,
                custo_aquisicao_est,
                custo_reforma_est,
                custo_desocupacao_est,
                lucro_estimado,
                retorno_pct,
                score_total,
                score_desconto,
                score_liquidez,
                score_risco,
                score_regiao,
                resumo_ia,
                pesquisado_em
            """,
            (score_regiao_int, score_regiao_int, numero_bem),
        )
        row = cur.fetchone()
        conn.commit()
        return _build_avaliacao_dict(row) if row else None
    finally:
        conn.close()


def obter_ai_analise_prospeccao_selecionado(numero_bem):
    _garantir_tabela_ai_analise()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT
                numero_bem,
                historico_chat,
                analise_texto,
                matricula_texto,
                created_at,
                updated_at
            FROM imoveis_selecionados_ai_analise
            WHERE numero_bem = %s
            LIMIT 1
            """,
            (numero_bem,),
        )
        row = cur.fetchone()
        if not row:
            return {
                "numero_bem": numero_bem,
                "historico_chat": [],
                "analise_texto": None,
                "matricula_texto": None,
                "created_at": None,
                "updated_at": None,
            }
        historico_chat = row["historico_chat"] or []
        analise_texto = row["analise_texto"]
        if not analise_texto:
            analise_texto = _inferir_analise_texto_do_historico(historico_chat)
        return {
            "numero_bem": row["numero_bem"],
            "historico_chat": historico_chat,
            "analise_texto": analise_texto,
            "matricula_texto": row["matricula_texto"],
            "created_at": _iso_or_none(row["created_at"]),
            "updated_at": _iso_or_none(row["updated_at"]),
        }
    finally:
        conn.close()


def salvar_ai_analise_prospeccao_selecionado(numero_bem, analise_texto=None, historico_chat=None, matricula_texto=None):
    _garantir_tabela_ai_analise()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            INSERT INTO imoveis_selecionados_ai_analise (
                numero_bem,
                historico_chat,
                analise_texto,
                matricula_texto
            )
            VALUES (%s, COALESCE(%s::jsonb, '[]'::jsonb), %s, %s)
            ON CONFLICT (numero_bem) DO UPDATE
            SET
                historico_chat = COALESCE(EXCLUDED.historico_chat, imoveis_selecionados_ai_analise.historico_chat),
                analise_texto = COALESCE(EXCLUDED.analise_texto, imoveis_selecionados_ai_analise.analise_texto),
                matricula_texto = COALESCE(EXCLUDED.matricula_texto, imoveis_selecionados_ai_analise.matricula_texto),
                updated_at = now()
            RETURNING
                numero_bem,
                historico_chat,
                analise_texto,
                matricula_texto,
                created_at,
                updated_at
            """,
            (
                numero_bem,
                json.dumps(historico_chat) if historico_chat is not None else None,
                analise_texto,
                matricula_texto,
            ),
        )
        row = cur.fetchone()
        conn.commit()
        return {
            "numero_bem": row["numero_bem"],
            "historico_chat": row["historico_chat"] or [],
            "analise_texto": row["analise_texto"],
            "matricula_texto": row["matricula_texto"],
            "created_at": _iso_or_none(row["created_at"]),
            "updated_at": _iso_or_none(row["updated_at"]),
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _inferir_analise_texto_do_historico(historico_chat):
    if not isinstance(historico_chat, list):
        return None
    for mensagem in reversed(historico_chat):
        if not isinstance(mensagem, dict):
            continue
        if mensagem.get("role") != "assistant":
            continue
        content = (mensagem.get("content") or "").strip()
        if content:
            return content
    return None


def criar_job_ai_prospeccao(numero_bem, tipo, input_payload=None, *, created_by):
    if not isinstance(created_by, int) or isinstance(created_by, bool) or created_by < 1:
        raise ValueError("O pedido de IA precisa de um usuário autenticado.")
    conn, cur = conectar()
    try:
        cur.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"ia_jobs:{numero_bem}:{tipo}",),
        )
        input_json = json.dumps(input_payload or {})
        cur.execute(
            """
            UPDATE ia_jobs
               SET status = 'error',
                   erro = COALESCE(
                       NULLIF(erro, ''),
                       'Job expirado por inatividade antes de concluir o processamento.'
                   ),
                   updated_at = now()
             WHERE numero_bem = %s
               AND tipo = %s
               AND status IN ('pending', 'processing')
               AND COALESCE(updated_at, created_at) < (now() - interval '20 minutes')
            """,
            (numero_bem, tipo),
        )

        cur.execute(
            """
            SELECT id, numero_bem, tipo, status
            FROM ia_jobs
            WHERE numero_bem = %s
              AND tipo = %s
              AND created_by = %s
              AND (%s <> 'chat' OR input->>'mensagem' = (%s::jsonb)->>'mensagem')
              AND status IN ('pending', 'processing')
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (numero_bem, tipo, created_by, tipo, input_json),
        )
        existente = cur.fetchone()
        if existente:
            conn.commit()
            return {
                "job_id": str(existente["id"]),
                "numero_bem": existente["numero_bem"],
                "tipo": existente["tipo"],
                "status": existente["status"],
            }

        job_id = str(uuid.uuid4())
        cur.execute(
            """
            INSERT INTO ia_jobs (
                id,
                numero_bem,
                tipo,
                input,
                created_by,
                status
            )
            VALUES (%s, %s, %s, %s::jsonb, %s, 'pending')
            RETURNING id, numero_bem, tipo, status
            """,
            (
                job_id,
                numero_bem,
                tipo,
                input_json,
                created_by,
            ),
        )
        row = cur.fetchone()
        conn.commit()
        return {
            "job_id": str(row["id"]),
            "numero_bem": row["numero_bem"],
            "tipo": row["tipo"],
            "status": row["status"],
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def obter_job_ai_prospeccao(job_id, numero_bem=None):
    conn, cur = conectar()
    try:
        params = [job_id]
        sql = """
            SELECT id, numero_bem, tipo, status, resultado, erro
            FROM ia_jobs
            WHERE id = %s
        """
        if numero_bem:
            sql += " AND numero_bem = %s"
            params.append(numero_bem)
        sql += " LIMIT 1"
        cur.execute(sql, params)
        row = cur.fetchone()
        if not row:
            return None
        return {
            "job_id": str(row["id"]),
            "numero_bem": row["numero_bem"],
            "tipo": row["tipo"],
            "status": row["status"],
            "resultado": row["resultado"],
            "erro": row["erro"],
        }
    finally:
        conn.close()


def _ultima_sugestao_premissas(cur, numero_bem):
    cur.execute(
        """
        SELECT id, revisao, schema_versao, avaliacao_publicada_em, origem, payload
        FROM imoveis_ai_premissas
        WHERE numero_bem = %s
        ORDER BY revisao DESC
        LIMIT 1
        """,
        (numero_bem,),
    )
    return cur.fetchone()


def _anexar_sugestao_premissas(cur, numero_bem, row, resultado):
    sugestao = _ultima_sugestao_premissas(cur, numero_bem)
    if not sugestao:
        return
    meta = resultado["meta"]
    meta["avaliacao_ia_atualizada_em"] = sugestao["avaliacao_publicada_em"].isoformat()
    try:
        cenario, campos, avisos = interpretar_premissas(sugestao)
    except ValueError as erro:
        meta["erro_premissas_ia"] = str(erro)
        return
    meta["sugestao_premissas"] = {
        "id": str(sugestao["id"]),
        "revisao": sugestao["revisao"],
        "publicada_em": meta["avaliacao_ia_atualizada_em"],
        "origem": sugestao["origem"],
        "adotada": row["premissas_ai_id"] == sugestao["id"],
        "cenario": cenario,
        "campos": campos,
        "avisos": avisos,
    }


def _bloquear_premissas_manuais(cur, numero_bem):
    cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"premissas:{numero_bem}",))
    cur.execute(
        "SELECT * FROM imoveis_selecionados_analise WHERE numero_bem = %s FOR UPDATE",
        (numero_bem,),
    )
    return cur.fetchone() or {}


def adotar_premissas_prospeccao(numero_bem, pedido, obter_analise, usuario_id, usuario_nome):
    if not isinstance(pedido, dict) or not pedido.get("id") or "versao_manual" not in pedido:
        raise ValueError("Informe a revisão da avaliação e a versão das premissas conferidas.")
    atual = obter_analise(numero_bem)
    if atual is None:
        return None
    if atual["meta"]["updated_at"] != pedido["versao_manual"]:
        raise RuntimeError("As premissas mudaram. Reabra a ficha para conferir os novos valores.")
    conn, cur = conectar()
    try:
        anterior = _bloquear_premissas_manuais(cur, numero_bem)
        versao = anterior.get("updated_at")
        if pedido["versao_manual"] != (versao.isoformat() if versao else None):
            raise RuntimeError("As premissas mudaram. Reabra a ficha para conferir os novos valores.")
        sugestao = _ultima_sugestao_premissas(cur, numero_bem)
        if not sugestao or pedido["id"] != str(sugestao["id"]):
            raise RuntimeError("A revisão da avaliação mudou. Reabra a ficha para conferir os novos valores.")
        if anterior.get("premissas_ai_id") == sugestao["id"]:
            raise RuntimeError("Esta revisão já foi adotada.")
        _, sugeridos, _ = interpretar_premissas(sugestao)
        alteracoes = {campo: valor for campo, valor in sugeridos.items() if valor is not None}
        if not alteracoes:
            raise ValueError("A avaliação não publicou valores para adotar.")
        dados = {**atual["inputs"], **alteracoes}
        for percentual, valor in (
            ("itbi_percentual", "itbi_valor"),
            ("comissao_leiloeiro_percentual", "comissao_leiloeiro_valor"),
            ("comissao_corretor_percentual", "comissao_corretor_valor"),
            ("ganho_capital_percentual", "ganho_capital_valor"),
        ):
            if percentual in alteracoes or (
                percentual == "itbi_percentual" and "itbi_base_calculo" in alteracoes
            ):
                dados[valor] = None
        cur.execute(
            """
            INSERT INTO imoveis_analise_historico_premissas (
                numero_bem, premissas_ai_id, premissas_anteriores, adotado_por
            )
            SELECT numero_bem, %s, to_jsonb(a), %s
            FROM imoveis_selecionados_analise a WHERE numero_bem = %s
            """,
            (sugestao["id"], usuario_id, numero_bem),
        )
        _upsert_analise_prospeccao(
            cur, numero_bem, calcular_analise_prospeccao(dados),
            usuario_id, usuario_nome, sugestao["id"],
        )
        conn.commit()
    finally:
        conn.close()
    return obter_analise(numero_bem)


def _montar_resposta_analise_prospeccao(row, numero_bem):
    avaliacao = _build_avaliacao_dict(row)
    tem_analise_salva = row["valor_base_operacao"] is not None or row["valor_estimado_venda"] is not None

    if tem_analise_salva:
        dados = {
            "numero_bem": row["numero_bem"],
            "link_google_maps": row["link_google_maps"],
            "valor_base_operacao": float(row["valor_base_operacao"]) if row["valor_base_operacao"] is not None else None,
            "tempo_operacao_meses": row["tempo_operacao_meses"] if row["tempo_operacao_meses"] is not None else 12,
            "valor_maximo_lance": float(row["valor_maximo_lance"]) if row["valor_maximo_lance"] is not None else (float(row.get("valor_maximo")) if row.get("valor_maximo") is not None else 0.0),
            "percentual_financiamento": float(row["percentual_financiamento"]) if row["percentual_financiamento"] is not None else 0.0,
            "prestacao_mensal_financiamento": float(row["prestacao_mensal_financiamento"]) if row["prestacao_mensal_financiamento"] is not None else 0.0,
            "valor_estimado_venda": _float_or_none(row["valor_estimado_venda"]),
            "reforma": float(row["reforma"]) if row["reforma"] is not None else 0.0,
            "condominio_atraso": float(row["condominio_atraso"]) if row["condominio_atraso"] is not None else 0.0,
            "iptu_atraso": float(row["iptu_atraso"]) if row["iptu_atraso"] is not None else 0.0,
            "desocupacao": float(row["desocupacao"]) if row["desocupacao"] is not None else 0.0,
            "itbi_percentual": float(row["itbi_percentual"]) if row["itbi_percentual"] is not None else None,
            "itbi_valor": float(row["itbi_valor"]) if row["itbi_valor"] is not None else None,
            "itbi_base_calculo": _float_or_none(row.get("itbi_base_calculo")),
            "outros_custos": row.get("outros_custos") or [],
            "documentacao": float(row["documentacao"]) if row["documentacao"] is not None else 0.0,
            "manutencao_agua_mensal": float(row["manutencao_agua_mensal"]) if row["manutencao_agua_mensal"] is not None else 0.0,
            "manutencao_luz_mensal": float(row["manutencao_luz_mensal"]) if row["manutencao_luz_mensal"] is not None else 0.0,
            "manutencao_condominio_mensal": float(row["manutencao_condominio_mensal"]) if row["manutencao_condominio_mensal"] is not None else 0.0,
            "manutencao_iptu_mensal": float(row["manutencao_iptu_mensal"]) if row["manutencao_iptu_mensal"] is not None else 0.0,
            "comissao_leiloeiro_percentual": float(row["comissao_leiloeiro_percentual"]) if row["comissao_leiloeiro_percentual"] is not None else None,
            "comissao_leiloeiro_valor": float(row["comissao_leiloeiro_valor"]) if row["comissao_leiloeiro_valor"] is not None else None,
            "comissao_corretor_percentual": float(row["comissao_corretor_percentual"]) if row["comissao_corretor_percentual"] is not None else None,
            "comissao_corretor_valor": float(row["comissao_corretor_valor"]) if row["comissao_corretor_valor"] is not None else None,
            "ganho_capital_percentual": float(row["ganho_capital_percentual"]) if row["ganho_capital_percentual"] is not None else None,
            "ganho_capital_valor": float(row["ganho_capital_valor"]) if row["ganho_capital_valor"] is not None else None,
        }
        calculada = calcular_analise_prospeccao(dados)
        prefill_source = "manual_existente"
    else:
        calculada = _build_prefill_analise_motor2(
            {
                "valor_venda": row.get("lance_recomendado"),
                "valor_avaliacao": None,
                "financia": row.get("financia"),
            },
            avaliacao,
        )
        prefill_source = "motor2" if avaliacao else "padrao"

    return {
        "numero_bem": numero_bem,
        "inputs": calculada,
        "calculos": {
            "venda_estimada_pendente": calculada["venda_estimada_pendente"],
            "despesas_unicas": calculada["despesas_unicas"],
            "despesa_mensal_total": calculada["despesa_mensal_total"],
            "despesas_mensais_projetadas": calculada["despesas_mensais_projetadas"],
            "custo_financiamento_projetado": calculada["custo_financiamento_projetado"],
            "valor_financiado": calculada["valor_financiado"],
            "desembolso_aquisicao": calculada["desembolso_aquisicao"],
            "custo_total_imovel": calculada["custo_total_imovel"],
            "capital_investido_estimado": calculada["capital_investido_estimado"],
            "base_ganho_capital": calculada["base_ganho_capital"],
            "lucro_esperado_valor": calculada["lucro_esperado_valor"],
            "roi_esperado_percentual": calculada["roi_esperado_percentual"],
            "roi_esperado_valor": calculada["roi_esperado_valor"],
        },
        "meta": {
            "prefill_source": prefill_source,
            "premissas_adotadas_da_ia": bool(row.get("premissas_ai_id")),
            "avaliacao_ia_atualizada_em": (
                row["avaliacao_ia_atualizada_em"].isoformat()
                if row.get("avaliacao_ia_atualizada_em") else None
            ),
            "contexto_oferta": _contexto_oferta_resposta(row),
            "avaliacao_automatica": avaliacao,
            "created_by": row["created_by"],
            "created_by_name": row["created_by_name"],
            "updated_by": row["updated_by"],
            "updated_by_name": row["updated_by_name"],
            "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
        },
    }


def obter_analise_prospeccao_selecionado(numero_bem):
    _garantir_colunas_prospeccao_autoria()
    _garantir_tabela_prospeccao_analise()
    _garantir_tabela_ai_analise()
    conn, cur = conectar()
    try:
        cur.execute(
            f"""
            SELECT
                s.numero_bem,
                s.valor_maximo,
                a.link_google_maps,
                a.valor_base_operacao,
                a.tempo_operacao_meses,
                a.valor_maximo_lance,
                a.percentual_financiamento,
                a.prestacao_mensal_financiamento,
                a.valor_estimado_venda,
                a.reforma,
                a.condominio_atraso,
                a.iptu_atraso,
                a.desocupacao,
                a.itbi_percentual,
                a.itbi_valor,
                a.documentacao,
                a.manutencao_agua_mensal,
                a.manutencao_luz_mensal,
                a.manutencao_condominio_mensal,
                a.manutencao_iptu_mensal,
                a.comissao_leiloeiro_percentual,
                a.comissao_leiloeiro_valor,
                a.comissao_corretor_percentual,
                a.comissao_corretor_valor,
                a.ganho_capital_percentual,
                a.ganho_capital_valor,
                a.created_by,
                COALESCE(NULLIF(cu.name, ''), NULLIF(a.created_by_name, ''), cu.email) AS created_by_name,
                a.updated_by,
                COALESCE(NULLIF(uu.name, ''), NULLIF(a.updated_by_name, ''), uu.email) AS updated_by_name,
                a.created_at,
                a.updated_at,
                a.itbi_base_calculo,
                a.outros_custos,
                a.premissas_ai_id,
                ai.updated_at AS avaliacao_ia_atualizada_em,
                v.valor_venda,
                v.valor_avaliacao,
                COALESCE(s.valor_maximo, v.valor_venda, v.valor_avaliacao) AS valor_minimo,
                v.financia,
                ctx.lance_recomendado,
                to_jsonb(ctx) AS contexto_oferta,
                {_ultimo_visto_sql("ctx")} AS ultimo_visto_em,
                prospeccao_motivos_revisao(to_jsonb(ctx), %s) AS motivos_revisao,
                av.numero_bem AS avaliacao_numero_bem,
                av.preco_m2_regiao,
                av.fonte_pesquisa,
                av.valor_estimado_venda AS avaliacao_valor_estimado_venda,
                av.custo_aquisicao_est,
                av.custo_reforma_est,
                av.custo_desocupacao_est,
                av.lucro_estimado,
                av.retorno_pct,
                av.score_total,
                av.score_desconto,
                av.score_liquidez,
                av.score_risco,
                av.score_regiao,
                av.resumo_ia,
                av.pesquisado_em
            FROM imoveis_selecionados s
            LEFT JOIN vw_prospeccoes_contexto ctx ON ctx.numero_bem = s.numero_bem
            LEFT JOIN imoveis_selecionados_analise a
                ON a.numero_bem = s.numero_bem
            LEFT JOIN vw_imoveis_prospeccao_latest v
                ON v.numero_bem = s.numero_bem
            LEFT JOIN imoveis_selecionados_ai_analise ai
                ON ai.numero_bem = s.numero_bem
                AND NULLIF(BTRIM(ai.analise_texto), '') IS NOT NULL
            LEFT JOIN avaliacoes av
                ON av.numero_bem = s.numero_bem
            LEFT JOIN users cu
                ON cu.id = a.created_by
            LEFT JOIN users uu
                ON uu.id = a.updated_by
            WHERE s.numero_bem = %s
            LIMIT 1
            """,
            (PROSPECCAO_AVALIACAO_VALIDADE_DIAS, numero_bem),
        )
        row = cur.fetchone()
        if not row:
            return None
        resultado = _montar_resposta_analise_prospeccao(row, numero_bem)
        _anexar_sugestao_premissas(cur, numero_bem, row, resultado)
        return resultado
    finally:
        conn.close()


def obter_analise_prospeccao_capturado(numero_bem):
    _garantir_tabela_prospeccao_analise()
    _garantir_tabela_ai_analise()
    conn, cur = conectar()
    try:
        cur.execute(
            f"""
            SELECT
                v.numero_bem,
                NULL::NUMERIC AS valor_maximo,
                a.link_google_maps,
                a.valor_base_operacao,
                a.tempo_operacao_meses,
                a.valor_maximo_lance,
                a.percentual_financiamento,
                a.prestacao_mensal_financiamento,
                a.valor_estimado_venda,
                a.reforma,
                a.condominio_atraso,
                a.iptu_atraso,
                a.desocupacao,
                a.itbi_percentual,
                a.itbi_valor,
                a.documentacao,
                a.manutencao_agua_mensal,
                a.manutencao_luz_mensal,
                a.manutencao_condominio_mensal,
                a.manutencao_iptu_mensal,
                a.comissao_leiloeiro_percentual,
                a.comissao_leiloeiro_valor,
                a.comissao_corretor_percentual,
                a.comissao_corretor_valor,
                a.ganho_capital_percentual,
                a.ganho_capital_valor,
                a.created_by,
                COALESCE(NULLIF(cu.name, ''), NULLIF(a.created_by_name, ''), cu.email) AS created_by_name,
                a.updated_by,
                COALESCE(NULLIF(uu.name, ''), NULLIF(a.updated_by_name, ''), uu.email) AS updated_by_name,
                a.created_at,
                a.updated_at,
                a.itbi_base_calculo,
                a.outros_custos,
                a.premissas_ai_id,
                ai.updated_at AS avaliacao_ia_atualizada_em,
                v.valor_venda,
                v.valor_avaliacao,
                v.financia,
                ctx.lance_recomendado,
                to_jsonb(ctx) AS contexto_oferta,
                {_ultimo_visto_sql("ctx")} AS ultimo_visto_em,
                prospeccao_motivos_revisao(to_jsonb(ctx), %s) AS motivos_revisao,
                av.numero_bem AS avaliacao_numero_bem,
                av.preco_m2_regiao,
                av.fonte_pesquisa,
                av.valor_estimado_venda AS avaliacao_valor_estimado_venda,
                av.custo_aquisicao_est,
                av.custo_reforma_est,
                av.custo_desocupacao_est,
                av.lucro_estimado,
                av.retorno_pct,
                av.score_total,
                av.score_desconto,
                av.score_liquidez,
                av.score_risco,
                av.score_regiao,
                av.resumo_ia,
                av.pesquisado_em
            FROM vw_imoveis_prospeccao_latest v
            LEFT JOIN vw_prospeccoes_contexto ctx ON ctx.numero_bem = v.numero_bem
            LEFT JOIN imoveis_selecionados_analise a
                ON a.numero_bem = v.numero_bem
            LEFT JOIN imoveis_selecionados_ai_analise ai
                ON ai.numero_bem = v.numero_bem
                AND NULLIF(BTRIM(ai.analise_texto), '') IS NOT NULL
            LEFT JOIN avaliacoes av
                ON av.numero_bem = v.numero_bem
            LEFT JOIN users cu
                ON cu.id = a.created_by
            LEFT JOIN users uu
                ON uu.id = a.updated_by
            WHERE v.numero_bem = %s
            LIMIT 1
            """,
            (PROSPECCAO_AVALIACAO_VALIDADE_DIAS, numero_bem),
        )
        row = cur.fetchone()
        if not row:
            return None
        resultado = _montar_resposta_analise_prospeccao(row, numero_bem)
        _anexar_sugestao_premissas(cur, numero_bem, row, resultado)
        return resultado
    finally:
        conn.close()


def _upsert_analise_prospeccao(
    cur, numero_bem, calculada, current_user_id=None, current_user_name=None, premissas_ai_id=None
):
    cur.execute(
        """
        INSERT INTO imoveis_selecionados_analise (
            numero_bem,
            link_google_maps,
            valor_base_operacao,
            tempo_operacao_meses,
            valor_maximo_lance,
            percentual_financiamento,
            prestacao_mensal_financiamento,
            valor_estimado_venda,
            reforma,
            condominio_atraso,
            iptu_atraso,
            desocupacao,
            itbi_percentual,
            itbi_valor,
            documentacao,
            manutencao_agua_mensal,
            manutencao_luz_mensal,
            manutencao_condominio_mensal,
            manutencao_iptu_mensal,
            comissao_leiloeiro_percentual,
            comissao_leiloeiro_valor,
            comissao_corretor_percentual,
            comissao_corretor_valor,
            ganho_capital_percentual,
            ganho_capital_valor,
            created_by,
            created_by_name,
            updated_by,
            updated_by_name,
            itbi_base_calculo,
            outros_custos,
            premissas_ai_id,
            oferta_referencia
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s::jsonb, %s,
            (SELECT prospeccao_oferta_referencia(to_jsonb(p))
             FROM vw_imoveis_prospeccao_latest p WHERE p.numero_bem = %s)
        )
        ON CONFLICT (numero_bem) DO UPDATE
        SET
            oferta_referencia = EXCLUDED.oferta_referencia,
            link_google_maps = EXCLUDED.link_google_maps,
            valor_base_operacao = EXCLUDED.valor_base_operacao,
            tempo_operacao_meses = EXCLUDED.tempo_operacao_meses,
            valor_maximo_lance = EXCLUDED.valor_maximo_lance,
            percentual_financiamento = EXCLUDED.percentual_financiamento,
            prestacao_mensal_financiamento = EXCLUDED.prestacao_mensal_financiamento,
            valor_estimado_venda = EXCLUDED.valor_estimado_venda,
            reforma = EXCLUDED.reforma,
            condominio_atraso = EXCLUDED.condominio_atraso,
            iptu_atraso = EXCLUDED.iptu_atraso,
            desocupacao = EXCLUDED.desocupacao,
            itbi_percentual = EXCLUDED.itbi_percentual,
            itbi_valor = EXCLUDED.itbi_valor,
            documentacao = EXCLUDED.documentacao,
            manutencao_agua_mensal = EXCLUDED.manutencao_agua_mensal,
            manutencao_luz_mensal = EXCLUDED.manutencao_luz_mensal,
            manutencao_condominio_mensal = EXCLUDED.manutencao_condominio_mensal,
            manutencao_iptu_mensal = EXCLUDED.manutencao_iptu_mensal,
            comissao_leiloeiro_percentual = EXCLUDED.comissao_leiloeiro_percentual,
            comissao_leiloeiro_valor = EXCLUDED.comissao_leiloeiro_valor,
            comissao_corretor_percentual = EXCLUDED.comissao_corretor_percentual,
            comissao_corretor_valor = EXCLUDED.comissao_corretor_valor,
            ganho_capital_percentual = EXCLUDED.ganho_capital_percentual,
            ganho_capital_valor = EXCLUDED.ganho_capital_valor,
            updated_by = EXCLUDED.updated_by,
            updated_by_name = EXCLUDED.updated_by_name,
            itbi_base_calculo = EXCLUDED.itbi_base_calculo,
            outros_custos = EXCLUDED.outros_custos,
            premissas_ai_id = EXCLUDED.premissas_ai_id,
            updated_at = clock_timestamp()
        """,
        (
            numero_bem,
            calculada["link_google_maps"],
            calculada["valor_base_operacao"],
            calculada["tempo_operacao_meses"],
            calculada["valor_maximo_lance"],
            calculada["percentual_financiamento"],
            calculada["prestacao_mensal_financiamento"],
            calculada["valor_estimado_venda"],
            calculada["reforma"],
            calculada["condominio_atraso"],
            calculada["iptu_atraso"],
            calculada["desocupacao"],
            calculada["itbi_percentual"],
            calculada["itbi_valor"],
            calculada["documentacao"],
            calculada["manutencao_agua_mensal"],
            calculada["manutencao_luz_mensal"],
            calculada["manutencao_condominio_mensal"],
            calculada["manutencao_iptu_mensal"],
            calculada["comissao_leiloeiro_percentual"],
            calculada["comissao_leiloeiro_valor"],
            calculada["comissao_corretor_percentual"],
            calculada["comissao_corretor_valor"],
            calculada["ganho_capital_percentual"],
            calculada["ganho_capital_valor"],
            current_user_id,
            current_user_name,
            current_user_id,
            current_user_name,
            calculada["itbi_base_calculo"],
            json.dumps(calculada["outros_custos"]),
            premissas_ai_id,
            numero_bem,
        ),
    )


def salvar_analise_prospeccao_selecionado(numero_bem, payload, current_user_id=None, current_user_name=None):
    _garantir_colunas_prospeccao_autoria()
    _garantir_tabela_prospeccao_analise()
    conn, cur = conectar()
    try:
        cur.execute(
            "SELECT 1 FROM imoveis_selecionados WHERE numero_bem = %s LIMIT 1",
            (numero_bem,),
        )
        if not cur.fetchone():
            return None

        anterior = _bloquear_premissas_manuais(cur, numero_bem)
        calculada = calcular_analise_prospeccao({
            **(payload or {}),
            "numero_bem": numero_bem,
            "itbi_base_calculo": anterior.get("itbi_base_calculo"),
            "outros_custos": anterior.get("outros_custos"),
        })
        _upsert_analise_prospeccao(cur, numero_bem, calculada, current_user_id, current_user_name)
        conn.commit()
    finally:
        conn.close()

    return obter_analise_prospeccao_selecionado(numero_bem)


def salvar_analise_prospeccao_capturado(numero_bem, payload, current_user_id=None, current_user_name=None):
    _garantir_tabela_prospeccao_analise()
    conn, cur = conectar()
    try:
        cur.execute(
            "SELECT 1 FROM vw_imoveis_prospeccao_latest WHERE numero_bem = %s LIMIT 1",
            (numero_bem,),
        )
        if not cur.fetchone():
            return None

        anterior = _bloquear_premissas_manuais(cur, numero_bem)
        calculada = calcular_analise_prospeccao({
            **(payload or {}),
            "numero_bem": numero_bem,
            "itbi_base_calculo": anterior.get("itbi_base_calculo"),
            "outros_custos": anterior.get("outros_custos"),
        })
        _upsert_analise_prospeccao(cur, numero_bem, calculada, current_user_id, current_user_name)
        conn.commit()
    finally:
        conn.close()

    return obter_analise_prospeccao_capturado(numero_bem)


def inserir_prospeccao_selecionado(
    numero_bem,
    status="candidato",
    valor_maximo=None,
    prioridade=None,
    observacoes=None,
    created_by=None,
    created_by_name=None,
):
    _garantir_colunas_prospeccao_autoria()
    _garantir_tabela_prospeccao_observacoes()
    conn, cur = conectar()

    prioridade_val = None
    if isinstance(prioridade, str):
        normalized = prioridade.lower().replace("é", "e")
        if "alta" in normalized:
            prioridade_val = 3
        elif "baixa" in normalized:
            prioridade_val = 1
        elif "media" in normalized:
            prioridade_val = 2
    elif isinstance(prioridade, (int, float)):
        prioridade_val = int(prioridade)
    if prioridade_val is None:
        prioridade_val = 2  # padrão: média

    observacoes_val = (observacoes or "").strip() or None

    cur.execute(
        "SELECT observacoes FROM imoveis_selecionados WHERE numero_bem = %s",
        (numero_bem,),
    )
    row_existente = cur.fetchone()
    observacao_anterior = (row_existente[0].strip() if row_existente and row_existente[0] else None)

    cur.execute(
        """
        INSERT INTO imoveis_selecionados (
            numero_bem, status, valor_maximo, prioridade, observacoes, created_by, created_by_name, ativo
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)
        ON CONFLICT (numero_bem) DO UPDATE
        SET status = EXCLUDED.status,
            valor_maximo = EXCLUDED.valor_maximo,
            prioridade = EXCLUDED.prioridade,
            observacoes = EXCLUDED.observacoes,
            created_by = CASE
                WHEN COALESCE(imoveis_selecionados.ativo, TRUE) = FALSE THEN EXCLUDED.created_by
                ELSE imoveis_selecionados.created_by
            END,
            created_by_name = CASE
                WHEN COALESCE(imoveis_selecionados.ativo, TRUE) = FALSE THEN EXCLUDED.created_by_name
                ELSE imoveis_selecionados.created_by_name
            END,
            ativo = TRUE,
            inativado_em = NULL,
            inativado_por = NULL,
            inativado_por_name = NULL,
            updated_at = now()
        """,
        (
            numero_bem,
            status or "candidato",
            valor_maximo,
            prioridade_val,
            observacoes_val,
            created_by,
            created_by_name,
        ),
    )

    if observacoes_val and observacoes_val != observacao_anterior:
        cur.execute(
            """
            INSERT INTO imoveis_selecionados_observacoes (
                numero_bem, observacao, created_by, created_by_name
            )
            VALUES (%s, %s, %s, %s)
            """,
            (numero_bem, observacoes_val, created_by, created_by_name),
        )
    conn.commit()
    conn.close()
    return {"message": "Imóvel adicionado/atualizado em selecionados", "numero_bem": numero_bem}


def buscar_contexto_operacao_prospeccao_selecionado(numero_bem):
    _garantir_tabela_prospeccao_responsaveis()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT numero_bem, created_by, created_by_name, COALESCE(ativo, TRUE) AS ativo
            FROM imoveis_selecionados
            WHERE numero_bem = %s
            LIMIT 1
            """,
            (numero_bem,),
        )
        row = cur.fetchone()
        if not row:
            return None

        cur.execute(
            """
            SELECT user_id
            FROM imoveis_selecionados_responsaveis
            WHERE numero_bem = %s
            """,
            (numero_bem,),
        )
        responsavel_ids = [item[0] for item in cur.fetchall()]
        return {
            "numero_bem": row[0],
            "created_by": row[1],
            "created_by_name": row[2],
            "ativo": row[3],
            "responsavel_ids": responsavel_ids,
        }
    finally:
        conn.close()


def buscar_contexto_operacao_prospeccao_capturado(numero_bem):
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT numero_bem, cidade, uf, tipo_imovel
            FROM vw_imoveis_prospeccao_latest
            WHERE numero_bem = %s
            LIMIT 1
            """,
            (numero_bem,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "numero_bem": row["numero_bem"],
            "cidade": row["cidade"],
            "uf": row["uf"],
            "tipo_imovel": row["tipo_imovel"],
        }
    finally:
        conn.close()


def buscar_autoria_prospeccao_selecionado(numero_bem):
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT numero_bem, created_by, created_by_name, COALESCE(ativo, TRUE) AS ativo
            FROM imoveis_selecionados
            WHERE numero_bem = %s
            LIMIT 1
            """,
            (numero_bem,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "numero_bem": row[0],
            "created_by": row[1],
            "created_by_name": row[2],
            "ativo": row[3],
        }
    finally:
        conn.close()


def listar_prospectores_ativos():
    _garantir_tabela_usuarios()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT id, name, email, role
            FROM users
            WHERE COALESCE(is_active, TRUE) = TRUE
              AND role = 'prospector'
            ORDER BY COALESCE(NULLIF(name, ''), email), email
            """
        )
        rows = cur.fetchall()
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "email": row["email"],
                "role": row["role"],
            }
            for row in rows
        ]
    finally:
        conn.close()


def salvar_responsaveis_prospeccao_selecionado(
    numero_bem,
    user_ids,
    assigned_by=None,
    assigned_by_name=None,
):
    _garantir_tabela_prospeccao_responsaveis()
    conn, cur = conectar()
    try:
        cur.execute(
            """
            SELECT numero_bem
            FROM imoveis_selecionados
            WHERE numero_bem = %s
              AND COALESCE(ativo, TRUE) = TRUE
            LIMIT 1
            """,
            (numero_bem,),
        )
        if not cur.fetchone():
            return None

        normalized_ids = []
        for raw_id in user_ids or []:
            try:
                user_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if user_id not in normalized_ids:
                normalized_ids.append(user_id)

        if normalized_ids:
            cur.execute(
                """
                SELECT id
                FROM users
                WHERE id = ANY(%s)
                  AND COALESCE(is_active, TRUE) = TRUE
                  AND role = 'prospector'
                """,
                (normalized_ids,),
            )
            valid_ids = {row[0] for row in cur.fetchall()}
            invalid_ids = [user_id for user_id in normalized_ids if user_id not in valid_ids]
            if invalid_ids:
                raise ValueError("Há responsáveis inválidos ou inativos na seleção.")
        else:
            valid_ids = set()

        cur.execute(
            "DELETE FROM imoveis_selecionados_responsaveis WHERE numero_bem = %s",
            (numero_bem,),
        )

        for user_id in normalized_ids:
            if user_id not in valid_ids:
                continue
            cur.execute(
                """
                INSERT INTO imoveis_selecionados_responsaveis (
                    numero_bem,
                    user_id,
                    assigned_by,
                    assigned_by_name
                )
                VALUES (%s, %s, %s, %s)
                """,
                (numero_bem, user_id, assigned_by, assigned_by_name),
            )

        conn.commit()
    finally:
        conn.close()

    contexto = buscar_contexto_operacao_prospeccao_selecionado(numero_bem) or {}
    return {
        "numero_bem": numero_bem,
        "responsavel_ids": contexto.get("responsavel_ids", []),
    }


def excluir_prospeccao_selecionado(numero_bem, inativado_por=None, inativado_por_name=None):
    conn, cur = conectar()
    try:
        cur.execute(
            """
            UPDATE imoveis_selecionados
            SET
                ativo = FALSE,
                inativado_em = now(),
                inativado_por = %s,
                inativado_por_name = %s,
                updated_at = now()
            WHERE numero_bem = %s
              AND COALESCE(ativo, TRUE) = TRUE
            """,
            (inativado_por, inativado_por_name, numero_bem),
        )
        removidos = cur.rowcount
        conn.commit()
        if removidos == 0:
            return {"deleted": False, "numero_bem": numero_bem, "message": "Imóvel não encontrado em selecionados"}
        return {"deleted": True, "numero_bem": numero_bem, "message": "Imóvel removido da fila de selecionados"}
    finally:
        conn.close()


def listar_prospeccoes_meta():
    conn, cur = conectar()
    try:
        cur.execute("""
            WITH base AS MATERIALIZED (
                SELECT uf, cidade, fonte, tipo_venda, financia,
                       GREATEST(valor_leilao_1, valor_leilao_2, valor_venda) AS lance
                FROM vw_imoveis_prospeccao_latest
            )
            SELECT
                array_agg(DISTINCT uf ORDER BY uf) FILTER (WHERE uf IS NOT NULL AND uf <> '') AS ufs,
                array_agg(DISTINCT fonte ORDER BY fonte) FILTER (WHERE fonte IS NOT NULL AND fonte <> '') AS fontes,
                array_agg(DISTINCT tipo_venda ORDER BY tipo_venda)
                    FILTER (WHERE tipo_venda IS NOT NULL AND tipo_venda <> '') AS modalidades,
                array_agg(DISTINCT financia) FILTER (WHERE financia IS NOT NULL) AS financia,
                max(lance) FILTER (WHERE lance > 0) AS lance_maximo
            FROM base
        """, ())
        row = cur.fetchone()
        cur.execute("""
            SELECT DISTINCT TRIM(uf), TRIM(cidade)
            FROM vw_imoveis_prospeccao_latest
            WHERE NULLIF(TRIM(uf), '') IS NOT NULL AND cidade IS NOT NULL
        """, ())
        cidades_por_uf = {}
        for uf, cidade in cur.fetchall():
            cidades_por_uf.setdefault(uf, []).append(cidade)
        cidades_por_uf = {uf: sorted(cidades) for uf, cidades in cidades_por_uf.items()}
        cur.execute("""
            SELECT DISTINCT ON (fonte, uf) fonte, uf, concluida_em
            FROM prospeccao_capturas WHERE completa AND status = 'concluida'
            ORDER BY fonte, uf, concluida_em DESC, iniciada_em DESC, id DESC
        """, ())
        capturas = [{"fonte": r[0], "uf": r[1], "concluida_em": _iso_or_none(r[2])} for r in cur.fetchall()]
    finally:
        conn.close()
    return {
        "capturas_referencia": capturas,
        "ufs": sorted(row["ufs"] or []),
        "fontes": sorted(row["fontes"] or []),
        "modalidades": sorted(row["modalidades"] or []),
        "financia": sorted("sim" if valor else "nao" for valor in (row["financia"] or [])),
        "cidades_por_uf": cidades_por_uf,
        "lance_maximo": _float_or_none(row["lance_maximo"]),
    }


def atualizar_inserir_orcamentos(id_imovel, orcamentos):
    conn, cur = conectar()

    for item in orcamentos:
        id_grupo = item.get("id_grupo")
        orcamento = item.get("orcamento", 0)

        # Tenta atualizar
        cur.execute("""
            UPDATE orcamentos
            SET orcamento = %s
            WHERE id_imovel = %s AND id_grupo = %s
        """, (orcamento, id_imovel, id_grupo))

        # Se não encontrou registro para update, faz insert
        if cur.rowcount == 0:
            cur.execute("""
                INSERT INTO orcamentos (id_imovel, id_grupo, orcamento)
                VALUES (%s, %s, %s)
            """, (id_imovel, id_grupo, orcamento))

    conn.commit()
    conn.close()

    return {"message": "Orçamentos atualizados com sucesso!"}



def alterar_lancamento(id_lancamento, dados):
    _garantir_colunas_lancamentos_compartilhado()
    conn, cur = conectar()

    try:
        with conn.cursor() as cur:
            query = """
                UPDATE lancamentos
                SET
                    data = %s,
                    descricao = %s,
                    valor = %s,
                    id_categoria = %s,
                    id_imovel = %s,
                    id_situacao = %s,
                    paid_by_user_id = %s,
                    beneficiary_user_id = %s,
                    tipo_movimentacao = %s
                WHERE id = %s
            """

            # Converte a data antes de salvar
            data_formatada = converter_data(dados['data'])
            tipo_norm = _normalizar_tipo_movimentacao(dados.get("tipo_movimentacao"))

            cur.execute(query, (
                data_formatada,
                dados['descricao'],
                dados['valor'],
                dados['id_categoria'],
                dados['id_imovel'],
                dados['id_situacao'],
                _to_int_or_none(dados.get("paid_by_user_id")),
                _to_int_or_none(dados.get("beneficiary_user_id")),
                tipo_norm,
                id_lancamento
            ))

        conn.commit()
        print(f"Lançamento {id_lancamento} alterado com sucesso.")

    except Exception as e:
        conn.rollback()
        print(f"Erro ao alterar lançamento: {e}")
        raise e

    finally:
        conn.close()

def converter_data(data_str):
    """Converte datas de DD/MM/YYYY ou YYYY-MM-DD para YYYY-MM-DD.
    Lança exceção com mensagem clara se o formato for inválido."""
    try:
        # Tenta formato brasileiro
        if '/' in data_str:
            dia, mes, ano = data_str.split('/')
            return f"{ano}-{mes}-{dia}"
        # Tenta formato ISO já normalizado
        if '-' in data_str:
            partes = data_str.split('-')
            if len(partes) == 3 and len(partes[0]) == 4:
                return data_str
        raise ValueError(f"Formato de data inválido: {data_str}")
    except Exception:
        print(f"Erro ao converter data: {data_str}")
        raise ValueError("Data inválida. Use DD/MM/AAAA ou YYYY-MM-DD.") from None


def atualizar_lancamentos_em_lote(ids, updates):
    _garantir_colunas_lancamentos_compartilhado()
    if not isinstance(ids, list) or not ids:
        raise ValueError("Selecione pelo menos um lançamento")

    try:
        ids_normalizados = sorted({int(i) for i in ids})
    except Exception as exc:
        raise ValueError("IDs inválidos") from exc

    campos_permitidos = {
        "id_categoria",
        "id_imovel",
        "id_situacao",
        "data",
        "valor",
        "descricao",
        "paid_by_user_id",
        "beneficiary_user_id",
        "tipo_movimentacao",
    }
    if not isinstance(updates, dict) or not any(chave in campos_permitidos for chave in updates.keys()):
        raise ValueError("Informe pelo menos um campo para atualização")

    set_clauses = []
    valores = []

    conn, cur = conectar()

    try:
        cur.execute(
            """
            SELECT id, id_imovel, paid_by_user_id, COALESCE(tipo_movimentacao, 'despesa_imovel') AS tipo_movimentacao
            FROM lancamentos
            WHERE id = ANY(%s)
            """,
            (ids_normalizados,),
        )
        lancamentos_existentes = {
            (row["id"] if isinstance(row, dict) else row[0]): {
                "id_imovel": row["id_imovel"] if isinstance(row, dict) else row[1],
                "paid_by_user_id": row["paid_by_user_id"] if isinstance(row, dict) else row[2],
                "tipo_movimentacao": row["tipo_movimentacao"] if isinstance(row, dict) else row[3],
            }
            for row in cur.fetchall()
        }
        encontrados = sorted(lancamentos_existentes.keys())
        if not encontrados:
            raise LookupError("Nenhum lançamento encontrado")

        if "id_categoria" in updates:
            categoria_raw = updates.get("id_categoria")
            if categoria_raw in (None, ""):
                raise ValueError("Categoria inválida")
            try:
                categoria_id = int(categoria_raw)
            except Exception as exc:
                raise ValueError("Categoria inválida") from exc
            if categoria_id < 0:
                raise ValueError("Categoria inválida")
            if categoria_id != 0:
                cur.execute("SELECT 1 FROM categorias WHERE id = %s", (categoria_id,))
                if not cur.fetchone():
                    raise ValueError("Categoria não encontrada")
            set_clauses.append("id_categoria = %s")
            valores.append(categoria_id)

        if "id_imovel" in updates:
            imovel_raw = updates.get("id_imovel")
            if imovel_raw in (None, ""):
                raise ValueError("Imóvel inválido")
            try:
                imovel_id = int(imovel_raw)
            except Exception as exc:
                raise ValueError("Imóvel inválido") from exc
            cur.execute("SELECT 1 FROM imoveis WHERE id = %s", (imovel_id,))
            if not cur.fetchone():
                raise ValueError("Imóvel não encontrado")
            set_clauses.append("id_imovel = %s")
            valores.append(imovel_id)

        if "id_situacao" in updates:
            situacao_raw = updates.get("id_situacao")
            if situacao_raw in (None, ""):
                raise ValueError("Situação inválida")
            try:
                situacao = int(situacao_raw)
            except Exception as exc:
                raise ValueError("Situação inválida") from exc
            if situacao not in {0, 1}:
                raise ValueError("Situação inválida")
            set_clauses.append("id_situacao = %s")
            valores.append(situacao)

        if "data" in updates:
            data_raw = (updates.get("data") or "").strip()
            if not data_raw:
                raise ValueError("Data inválida")
            data_formatada = converter_data(data_raw)
            set_clauses.append("data = %s")
            valores.append(data_formatada)

        if "valor" in updates:
            valor_raw = updates.get("valor")
            if valor_raw in (None, ""):
                raise ValueError("Valor inválido")
            try:
                valor_num = float(valor_raw)
            except Exception as exc:
                raise ValueError("Valor inválido") from exc
            set_clauses.append("valor = %s")
            valores.append(valor_num)

        if "descricao" in updates:
            descricao_raw = (updates.get("descricao") or "").strip()
            if not descricao_raw:
                raise ValueError("Descrição inválida")
            set_clauses.append("descricao = %s")
            valores.append(descricao_raw)

        if "paid_by_user_id" in updates:
            paid_by_user_id = _to_int_or_none(updates.get("paid_by_user_id"))
            if paid_by_user_id is not None and not _validar_usuario_existe(cur, paid_by_user_id):
                raise ValueError("Pagador não encontrado ou inativo")
            set_clauses.append("paid_by_user_id = %s")
            valores.append(paid_by_user_id)

        if "beneficiary_user_id" in updates:
            beneficiary_user_id = _to_int_or_none(updates.get("beneficiary_user_id"))
            if beneficiary_user_id is not None and not _validar_usuario_existe(cur, beneficiary_user_id):
                raise ValueError("Beneficiário não encontrado ou inativo")
            set_clauses.append("beneficiary_user_id = %s")
            valores.append(beneficiary_user_id)

        if "tipo_movimentacao" in updates:
            tipo_norm = _normalizar_tipo_movimentacao(updates.get("tipo_movimentacao"))
            set_clauses.append("tipo_movimentacao = %s")
            valores.append(tipo_norm)

        if not set_clauses:
            raise ValueError("Nenhum campo válido para atualizar")

        imovel_id_update = locals().get("imovel_id")
        tipo_update = locals().get("tipo_norm")
        paid_by_update = locals().get("paid_by_user_id")
        for lancamento_id, atual in lancamentos_existentes.items():
            id_imovel_final = imovel_id_update if "id_imovel" in updates else atual["id_imovel"]
            tipo_final = tipo_update if "tipo_movimentacao" in updates else atual["tipo_movimentacao"]
            paid_by_final = paid_by_update if "paid_by_user_id" in updates else atual["paid_by_user_id"]
            _resolver_pagador_lancamento(cur, id_imovel_final, paid_by_final, tipo_final)

        valores.append(ids_normalizados)
        cur.execute(
            f"""
            UPDATE lancamentos
               SET {', '.join(set_clauses)}
             WHERE id = ANY(%s)
            """,
            tuple(valores),
        )
        conn.commit()
        return cur.rowcount
    except LookupError:
        conn.rollback()
        raise
    except ValueError:
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    if cidades:
        placeholders = ",".join(["LOWER(%s)"] * len(cidades))
        conditions.append(f"LOWER(cidade) IN ({placeholders})")
        params.extend([item.lower() for item in cidades])


# Tarefas do portal. A autorização usa os vínculos atuais do imóvel.
class TarefaConflito(ValueError):
    pass


def _registro_tarefas_json(registro):
    return {chave: valor.isoformat() if isinstance(valor, (date, datetime)) else valor
            for chave, valor in dict(registro).items()}


def _escopo_tarefas(usuario, alias='t'):
    from security import user_has_any_capability
    if user_has_any_capability(usuario, 'admin'):
        return 'TRUE', []
    prospector = user_has_any_capability(usuario, 'prospector')
    return (
        f"(({alias}.numero_bem IS NOT NULL AND %s) OR EXISTS ("
        f"SELECT 1 FROM imovel_socios s WHERE s.id_imovel = {alias}.imovel_id "
        "AND s.user_id = %s AND s.ativo = TRUE AND s.percentual_participacao > 0))",
        [prospector, usuario['id']],
    )


def _validar_contexto_tarefa(cur, usuario, numero_bem, imovel_id):
    from security import user_has_any_capability
    if bool(numero_bem) == bool(imovel_id):
        raise ValueError('Selecione um imóvel para a tarefa.')
    if numero_bem:
        if not user_has_any_capability(usuario, 'admin', 'prospector'):
            raise PermissionError('Sem acesso à prospecção.')
        cur.execute('SELECT 1 FROM imoveis_prospeccao WHERE numero_bem = %s LIMIT 1', (numero_bem,))
    else:
        scope, params = _escopo_tarefas(usuario, 't')
        cur.execute(f'SELECT 1 FROM (SELECT id AS imovel_id, NULL::text AS numero_bem FROM imoveis WHERE id = %s) t WHERE {scope}', [imovel_id] + params)
    if not cur.fetchone():
        raise PermissionError('Imóvel indisponível para seu usuário.')


def _normalizar_tarefa(dados):
    if not isinstance(dados, dict):
        raise ValueError('Informe os dados da tarefa.')
    if not isinstance(dados.get('titulo'), str) or not isinstance(dados.get('descricao', ''), str):
        raise ValueError('Título e descrição devem ser textos.')
    if 'arquivada' in dados and not isinstance(dados['arquivada'], bool):
        raise ValueError('Informe uma situação de arquivamento válida.')
    titulo = str(dados.get('titulo') or '').strip()
    descricao = str(dados.get('descricao') or '').strip()
    numero = str(dados.get('numero_bem') or '').strip() or None
    try:
        imovel_id = int(dados['imovel_id']) if dados.get('imovel_id') else None
        responsavel = int(dados['responsavel_id']) if dados.get('responsavel_id') else None
        prazo = date.fromisoformat(dados['prazo']) if dados.get('prazo') else None
    except (TypeError, ValueError):
        raise ValueError('Imóvel, responsável ou prazo inválido.')
    situacao = dados.get('situacao', 'a_fazer')
    origem = dados.get('origem', 'manual')
    if not 1 <= len(titulo) <= 200 or len(descricao) > 10000:
        raise ValueError('Informe um título de até 200 caracteres e descrição de até 10.000 caracteres.')
    if situacao not in {'a_fazer', 'concluida'} or origem not in {'manual', 'preparacao'}:
        raise ValueError('Situação ou origem da tarefa inválida.')
    if numero and len(numero) > 120:
        raise ValueError('Código do imóvel inválido.')
    return dict(titulo=titulo, descricao=descricao, numero_bem=numero, imovel_id=imovel_id,
                responsavel_id=responsavel, prazo=prazo, situacao=situacao, origem=origem)


def _validar_responsavel_tarefa(cur, usuario, tarefa):
    responsavel = tarefa['responsavel_id']
    if responsavel is None:
        return
    cur.execute('SELECT id, role, ARRAY(SELECT capability FROM user_capabilities uc WHERE uc.user_id=users.id) AS capabilities FROM users WHERE id = %s AND is_active = TRUE', (responsavel,))
    pessoa = cur.fetchone()
    if not pessoa:
        raise ValueError('Responsável indisponível.')
    # A mesma regra de acesso do portal vale para quem recebe a tarefa.
    _validar_contexto_tarefa(cur, dict(pessoa), tarefa['numero_bem'], tarefa['imovel_id'])


def listar_tarefas_portal(usuario, filtros):
    scope, params = _escopo_tarefas(usuario)
    clauses = [scope]
    for campo in ('numero_bem', 'imovel_id', 'responsavel_id', 'situacao'):
        if filtros.get(campo):
            clauses.append(f't.{campo} = %s')
            params.append(filtros[campo])
    etapa = filtros.get('etapa')
    if etapa in {'prospeccao', 'adquirido'}:
        clauses.append('t.numero_bem IS NOT NULL' if etapa == 'prospeccao' else 't.imovel_id IS NOT NULL')
    if filtros.get('arquivadas') != 'todas':
        clauses.append('t.arquivada_em IS NOT NULL' if filtros.get('arquivadas') == 'sim' else 't.arquivada_em IS NULL')
    if filtros.get('busca'):
        clauses.append("CONCAT_WS(' ', t.titulo, t.descricao, t.numero_bem, i.nome, p.cidade, p.bairro) ILIKE %s")
        params.append('%' + str(filtros['busca'])[:200].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%')
    if filtros.get('prazo') == 'atrasadas':
        clauses.extend(["t.prazo < (now() AT TIME ZONE 'America/Sao_Paulo')::date", "t.situacao = 'a_fazer'"])
    if filtros.get('responsavel') == 'sem':
        clauses.append('t.responsavel_id IS NULL')
    pagina = max(1, int(filtros.get('pagina') or 1))
    conn, cur = conectar()
    try:
        source = """FROM portal_tarefas t
          LEFT JOIN imoveis i ON i.id = t.imovel_id
          LEFT JOIN LATERAL (SELECT cidade, bairro, uf FROM imoveis_prospeccao p
            WHERE p.numero_bem = t.numero_bem ORDER BY coletado_em DESC LIMIT 1) p ON TRUE
          LEFT JOIN users u ON u.id = t.responsavel_id
          LEFT JOIN portal_intencoes_participacao ip ON ip.id = t.intencao_id"""
        where = ' AND '.join(clauses)
        cur.execute(f"SELECT count(*) AS total, count(*) FILTER (WHERE t.situacao='a_fazer') AS a_fazer, count(*) FILTER (WHERE t.situacao='concluida') AS concluidas {source} WHERE {where}", params)
        resumo = dict(cur.fetchone())
        cur.execute(f"""SELECT t.*, COALESCE(i.nome, NULLIF(CONCAT_WS(' · ', p.cidade, p.uf, p.bairro), ''), t.numero_bem) AS imovel_nome,
          COALESCE(u.name, u.email) AS responsavel_nome, ip.retirada_em AS intencao_retirada_em
          {source} WHERE {where}
          ORDER BY t.arquivada_em NULLS FIRST, t.situacao, t.prazo NULLS LAST, t.created_at DESC, t.id
          LIMIT 50 OFFSET %s""", params + [(pagina - 1) * 50])
        return dict(data=[_registro_tarefas_json(row) for row in cur.fetchall()], pagina=pagina, **resumo)
    finally:
        conn.close()


def opcoes_tarefas_portal(usuario, busca='', numero_bem=None, imovel_id=None):
    from security import user_has_any_capability
    conn, cur = conectar()
    try:
        scope, params = _escopo_tarefas(usuario, 't')
        cur.execute(f"SELECT id, nome FROM (SELECT id, nome, id AS imovel_id, NULL::text AS numero_bem FROM imoveis) t WHERE {scope} ORDER BY nome", params)
        adquiridos = [dict(row) for row in cur.fetchall()]
        capturados = []
        if user_has_any_capability(usuario, 'admin', 'prospector'):
            termo = '%' + str(busca)[:120].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
            cur.execute("""SELECT numero_bem, cidade, uf, bairro FROM (
              SELECT DISTINCT ON (numero_bem) numero_bem,cidade,uf,bairro FROM imoveis_prospeccao ORDER BY numero_bem,coletado_em DESC
              ) p WHERE CONCAT_WS(' ',numero_bem,cidade,bairro) ILIKE %s ORDER BY cidade,numero_bem LIMIT 30""", (termo,))
            capturados = [dict(row) for row in cur.fetchall()]
        pessoas = []
        if numero_bem or imovel_id:
            _validar_contexto_tarefa(cur, usuario, numero_bem, imovel_id)
            if numero_bem:
                cur.execute("SELECT id, COALESCE(name,email) AS nome FROM users WHERE is_active = TRUE AND (role IN ('admin','prospector') OR EXISTS (SELECT 1 FROM user_capabilities uc WHERE uc.user_id=users.id AND uc.capability IN ('admin','prospector'))) ORDER BY name,email")
            else:
                cur.execute("""SELECT u.id, COALESCE(u.name,u.email) AS nome FROM users u WHERE u.is_active = TRUE
                  AND (u.role='admin' OR EXISTS (SELECT 1 FROM user_capabilities uc WHERE uc.user_id=u.id AND uc.capability='admin') OR EXISTS (SELECT 1 FROM imovel_socios s WHERE s.user_id=u.id AND s.id_imovel=%s
                    AND s.ativo=TRUE AND s.percentual_participacao>0)) ORDER BY u.name,u.email""", (imovel_id,))
            pessoas = [dict(row) for row in cur.fetchall()]
        cur.execute(f"""SELECT DISTINCT t.numero_bem,t.imovel_id,COALESCE(i.nome,NULLIF(CONCAT_WS(' · ',p.cidade,p.uf,p.bairro),''),t.numero_bem) AS nome
          FROM portal_tarefas t LEFT JOIN imoveis i ON i.id=t.imovel_id
          LEFT JOIN LATERAL (SELECT cidade,uf,bairro FROM imoveis_prospeccao p WHERE p.numero_bem=t.numero_bem ORDER BY coletado_em DESC LIMIT 1) p ON TRUE WHERE {scope}
          ORDER BY nome""", params)
        contextos = [dict(row) for row in cur.fetchall()]
        cur.execute(f"SELECT DISTINCT u.id, COALESCE(u.name,u.email) AS nome FROM portal_tarefas t JOIN users u ON u.id=t.responsavel_id WHERE {scope} ORDER BY nome", params)
        pessoas_filtro = [dict(row) for row in cur.fetchall()]
        return dict(adquiridos=adquiridos, capturados=capturados, responsaveis=pessoas,
                    imoveis_com_tarefas=contextos, responsaveis_filtro=pessoas_filtro)
    finally:
        conn.close()


def salvar_tarefa_portal(usuario, dados, tarefa_id=None):
    normal = _normalizar_tarefa(dados)
    try:
        tarefa_id = str(uuid.UUID(str(tarefa_id or dados.get('id'))))
        versao = int(dados.get('versao') or 0)
    except (ValueError, TypeError):
        raise ValueError('Identificador da tarefa inválido.')
    conn, cur = conectar()
    try:
        intencao_id = None
        if normal['origem'] == 'preparacao':
            try:
                intencao_id = str(uuid.UUID(str(dados.get('intencao_id'))))
            except (TypeError, ValueError):
                raise ValueError('Selecione uma intenção de participação ativa.')
            # Retirada e edição seguem a mesma ordem de bloqueio.
            cur.execute('SELECT * FROM portal_intencoes_participacao WHERE id = %s AND numero_bem = %s FOR UPDATE', (intencao_id, normal['numero_bem']))
            intencao = cur.fetchone()
            if not intencao or intencao['retirada_em']:
                raise TarefaConflito('Registre uma intenção ativa para criar ou alterar tarefas de preparação.')
        scope, params = _escopo_tarefas(usuario)
        cur.execute(f'SELECT t.* FROM portal_tarefas t WHERE t.id = %s AND {scope} FOR UPDATE', [tarefa_id] + params)
        anterior = cur.fetchone()
        if anterior and not versao:
            # Reenvio da criação usa o mesmo identificador e os mesmos dados.
            if anterior['created_by'] == int(usuario['id']) and all(anterior[k] == v for k, v in normal.items()):
                return _registro_tarefas_json(anterior)
            raise TarefaConflito('Identificador já utilizado. Atualize a lista de tarefas.')
        if versao and not anterior:
            raise PermissionError('Tarefa indisponível para seu usuário.')
        if anterior and anterior['versao'] != versao:
            raise TarefaConflito('A tarefa foi alterada em outra sessão. Atualize a lista antes de salvar.')
        if anterior and normal['origem'] != anterior['origem']:
            raise ValueError('A origem da tarefa permanece vinculada ao seu registro inicial.')
        _validar_contexto_tarefa(cur, usuario, normal['numero_bem'], normal['imovel_id'])
        if not anterior or any(normal[k] != anterior[k] for k in ('responsavel_id', 'numero_bem', 'imovel_id')):
            _validar_responsavel_tarefa(cur, usuario, normal)
        if anterior and normal['origem'] == 'preparacao' and str(anterior['intencao_id']) != intencao_id:
            raise ValueError('A tarefa de preparação permanece vinculada à intenção original.')
        arquivada = bool(dados.get('arquivada', False))
        values = [normal[k] for k in ('titulo','descricao','numero_bem','imovel_id','responsavel_id','prazo','situacao','origem')]
        if anterior:
            cur.execute("""UPDATE portal_tarefas SET titulo=%s, descricao=%s, numero_bem=%s, imovel_id=%s,
              responsavel_id=%s, prazo=%s, situacao=%s, origem=%s, intencao_id=%s,
              arquivada_em=CASE WHEN %s THEN COALESCE(arquivada_em, now()) ELSE NULL END,
              concluida_em=CASE WHEN %s='concluida' THEN COALESCE(concluida_em, now()) ELSE NULL END,
              updated_at=now(), versao=versao+1 WHERE id=%s RETURNING *""",
              values + [intencao_id, arquivada, normal['situacao'], tarefa_id])
        else:
            cur.execute("""INSERT INTO portal_tarefas (titulo,descricao,numero_bem,imovel_id,responsavel_id,prazo,situacao,origem,intencao_id,id,created_by,concluida_em)
              VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s='concluida' THEN now() END)
              ON CONFLICT (id) DO NOTHING RETURNING *""", values + [intencao_id,tarefa_id,usuario['id'],normal['situacao']])
        salvo = cur.fetchone()
        if not salvo:
            raise TarefaConflito('A tarefa já foi recebida. Atualize a lista para consultar o resultado.')
        conn.commit()
        return _registro_tarefas_json(salvo)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def resumo_tarefas_portal(usuario, numeros):
    scope, params = _escopo_tarefas(usuario)
    conn, cur = conectar()
    try:
        cur.execute(f"""SELECT t.numero_bem, count(*) AS total,
          count(*) FILTER (WHERE t.situacao='a_fazer') AS a_fazer
          FROM portal_tarefas t WHERE {scope} AND t.numero_bem = ANY(%s) AND t.arquivada_em IS NULL GROUP BY t.numero_bem""", params + [numeros])
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def intencao_participacao_portal(usuario, numero_bem, acao='consultar', intencao_id=None):
    conn, cur = conectar()
    try:
        _validar_contexto_tarefa(cur, usuario, numero_bem, None)
        if acao == 'registrar':
            cur.execute("""INSERT INTO portal_intencoes_participacao (numero_bem,usuario_id) VALUES (%s,%s)
              ON CONFLICT (numero_bem,usuario_id) WHERE retirada_em IS NULL DO NOTHING""", (numero_bem,usuario['id']))
        if acao == 'retirar':
            cur.execute('SELECT id FROM portal_intencoes_participacao WHERE id=%s AND numero_bem=%s AND usuario_id=%s FOR UPDATE', (intencao_id,numero_bem,usuario['id']))
            if not cur.fetchone():
                raise PermissionError('Intenção indisponível para seu usuário.')
            cur.execute('UPDATE portal_intencoes_participacao SET retirada_em=COALESCE(retirada_em,now()) WHERE id=%s', (intencao_id,))
            cur.execute("UPDATE portal_tarefas SET arquivada_em=COALESCE(arquivada_em,now()),updated_at=now(),versao=versao+1 WHERE intencao_id=%s AND situacao='a_fazer' AND arquivada_em IS NULL", (intencao_id,))
        cur.execute('SELECT * FROM portal_intencoes_participacao WHERE numero_bem=%s AND usuario_id=%s AND retirada_em IS NULL', (numero_bem,usuario['id']))
        registro = cur.fetchone()
        if acao != 'consultar':
            conn.commit()
        return _registro_tarefas_json(registro) if registro else None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
