"""Contrato de premissas financeiras publicado pelo Funil."""

from datetime import datetime
from decimal import Decimal

CENARIOS = {"conservador", "base", "otimista"}
PERCENTUAIS = {
    "comissao_leiloeiro_percentual", "itbi_percentual",
    "comissao_corretor_percentual", "ganho_capital_percentual",
    "percentual_financiamento",
}
MENSALIDADES = (
    "manutencao_agua_mensal", "manutencao_luz_mensal",
    "manutencao_condominio_mensal", "manutencao_iptu_mensal",
)
CUSTOS = ("documentacao", "condominio_atraso", "iptu_atraso", "desocupacao", "reforma")
CAMPOS = PERCENTUAIS | set(MENSALIDADES) | set(CUSTOS) | {
    "valor_base_operacao", "tempo_operacao_meses", "itbi_base_calculo",
    "outros_custos", "prestacao_mensal_financiamento", "valor_estimado_venda",
}


def _numero(valor, limite=Decimal("999999999999.99")):
    if type(valor) not in (int, float, Decimal):
        raise ValueError("A avaliação contém uma premissa numérica inválida.")
    numero = Decimal(str(valor))
    if not numero.is_finite() or not 0 <= numero <= limite or numero != round(numero, 2):
        raise ValueError("A avaliação contém uma premissa fora do intervalo aceito.")
    return float(numero)


def _validar_valor(campo, valor):
    if valor is None:
        return None
    if campo == "outros_custos":
        if not isinstance(valor, list):
            raise ValueError("A avaliação contém uma lista inválida de outros custos.")
        itens = []
        for item in valor:
            if not isinstance(item, dict) or not isinstance(item.get("descricao"), str) or not item["descricao"].strip():
                raise ValueError("Cada custo adicional precisa de uma descrição.")
            itens.append({"descricao": item["descricao"].strip(), "valor": _numero(item.get("valor"))})
        return itens
    numero = _numero(valor, Decimal(100) if campo in PERCENTUAIS else Decimal("999999999999.99"))
    if campo == "tempo_operacao_meses":
        if not numero.is_integer() or not 1 <= numero <= 2147483647:
            raise ValueError("O prazo precisa ser um número inteiro positivo de meses.")
        return int(numero)
    return numero


def _campos(valores, metadados=()):
    if not isinstance(valores, dict) or (valores.keys() - CAMPOS - set(metadados)):
        raise ValueError("A avaliação tem campos incompatíveis com o contrato v1.")
    return {campo: _validar_valor(campo, valor) for campo, valor in valores.items() if campo in CAMPOS}


def _calcular_funil(valores):
    def obter(campo):
        return Decimal(str(valores.get(campo) or 0))

    lance = obter("valor_base_operacao")
    venda = obter("valor_estimado_venda")
    taxa_itbi = obter("itbi_percentual") / 100
    taxa_aquisicao = 1 + obter("comissao_leiloeiro_percentual") / 100
    base_itbi = valores.get("itbi_base_calculo")
    fixos = (
        sum(obter(campo) for campo in CUSTOS)
        + sum(obter(campo) for campo in MENSALIDADES) * obter("tempo_operacao_meses")
        + sum(Decimal(str(item["valor"])) for item in (valores.get("outros_custos") or []))
    )
    if base_itbi is None:
        taxa_aquisicao += taxa_itbi
    else:
        fixos += Decimal(str(base_itbi)) * taxa_itbi
    total = lance * taxa_aquisicao + fixos
    liquida = venda * (1 - obter("comissao_corretor_percentual") / 100)
    return {
        "roi_percentual": float(round((liquida - total) / total * 100, 2)) if total else None,
        "valor_maximo_lance": float(round(max(Decimal(0), (liquida / Decimal("1.40") - fixos) / taxa_aquisicao), 2)),
    }


def interpretar_premissas(row):
    payload = row["payload"]
    if row["schema_versao"] != 1 or not isinstance(payload, dict):
        raise ValueError("A versão das premissas da avaliação é incompatível.")
    try:
        publicada = datetime.fromisoformat(payload["avaliacao_publicada_em"].replace("Z", "+00:00"))
    except (AttributeError, KeyError, TypeError, ValueError) as erro:
        raise ValueError("A avaliação não contém uma data de publicação válida.") from erro
    if publicada != row["avaliacao_publicada_em"]:
        raise ValueError("As datas de publicação da avaliação são divergentes.")
    comuns = _campos(payload.get("premissas"))
    referencia = payload.get("cenario_referencia")
    cenarios = payload.get("cenarios")
    informados = payload.get("resultados_informados", [])
    if not isinstance(cenarios, list) or not isinstance(informados, list):
        raise ValueError("A avaliação não contém cenários válidos.")

    resultados = {}
    for informado in informados:
        if not isinstance(informado, dict) or informado.get("nome") not in CENARIOS:
            raise ValueError("A avaliação contém um resultado sem cenário válido.")
        resultados[informado["nome"]] = informado

    por_cenario = {}
    avisos = []
    for cenario in cenarios:
        nome = cenario.get("nome") if isinstance(cenario, dict) else None
        if nome not in CENARIOS or nome in por_cenario:
            raise ValueError("A avaliação contém um cenário inválido ou repetido.")
        valores = {**comuns, **_campos(cenario, ("nome", "descricao"))}
        por_cenario[nome] = valores
        recalculado = _calcular_funil(valores)
        for campo, tolerancia in (("roi_percentual", 1), ("valor_maximo_lance", 500)):
            informado = resultados.get(nome, {}).get(campo)
            calculado = recalculado[campo]
            if type(informado) not in (int, float) or calculado is None:
                continue
            if abs(Decimal(str(informado)) - Decimal(str(calculado))) > tolerancia:
                avisos.append({"cenario": nome, "campo": campo, "informado": informado, "calculado": calculado})
    if referencia not in por_cenario:
        raise ValueError("O cenário de referência da avaliação está ausente.")
    return referencia, por_cenario[referencia], avisos
