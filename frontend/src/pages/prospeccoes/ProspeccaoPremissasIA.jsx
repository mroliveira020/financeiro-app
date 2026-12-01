import React, { useState } from "react";
import styles from "./ProspeccaoDetailDesktop.module.css";

const labels = {
  valor_base_operacao: "Valor base da operação",
  valor_estimado_venda: "Valor estimado de venda",
  tempo_operacao_meses: "Prazo em meses",
  comissao_leiloeiro_percentual: "Comissão do leiloeiro",
  comissao_corretor_percentual: "Comissão do corretor",
  ganho_capital_percentual: "Imposto sobre ganho de capital",
  percentual_financiamento: "Percentual financiado",
  prestacao_mensal_financiamento: "Prestação mensal",
  itbi_percentual: "Alíquota de ITBI",
  itbi_base_calculo: "Base de cálculo do ITBI",
  documentacao: "Documentação",
  condominio_atraso: "Condomínio em atraso",
  iptu_atraso: "IPTU em atraso",
  desocupacao: "Desocupação",
  reforma: "Reforma",
  manutencao_agua_mensal: "Água mensal",
  manutencao_luz_mensal: "Luz mensal",
  manutencao_condominio_mensal: "Condomínio mensal",
  manutencao_iptu_mensal: "IPTU mensal",
  outros_custos: "Outros custos",
};

const isPercent = (campo) => campo.endsWith("_percentual") || campo.startsWith("percentual_");

export default function ProspeccaoPremissasIA({
  analise, onAdotar, formatarMoeda, formatarPercentual, formatarDataHoraCompacta,
}) {
  const [confirmando, setConfirmando] = useState(false);
  const [salvando, setSalvando] = useState(false);
  const [erro, setErro] = useState("");
  const sugestao = analise?.meta?.sugestao_premissas;
  if (!sugestao) {
    return analise?.meta?.erro_premissas_ia
      ? <p className={styles.premisesNotice}>{analise.meta.erro_premissas_ia}</p>
      : null;
  }
  const valores = Object.entries(sugestao.campos);
  const formatarValor = (campo, valor) => {
    if (valor == null) return "—";
    if (campo === "outros_custos") {
      return valor.map((item) => `${item.descricao} (${formatarMoeda(item.valor)})`).join(", ") || "Nenhum";
    }
    if (campo === "tempo_operacao_meses") return valor;
    return isPercent(campo) ? formatarPercentual(valor) : formatarMoeda(valor);
  };
  const adotar = async () => {
    setSalvando(true);
    setErro("");
    try {
      await onAdotar(sugestao.id);
      setConfirmando(false);
    } catch (error) {
      setErro(error?.response?.data?.error || "Não foi possível adotar as premissas.");
    } finally {
      setSalvando(false);
    }
  };
  return (
    <details className={styles.reportSection} open={confirmando || undefined}>
      <summary>Premissas sugeridas pela Avaliação IA</summary>
      <div className={styles.sectionBody}>
        <p>
          {sugestao.origem === "funil_conversa" ? "Funil Leilão" : "Motor automático"} · revisão {sugestao.revisao} ·
          {" "}{formatarDataHoraCompacta(sugestao.publicada_em)} · cenário {sugestao.cenario}
        </p>
        {sugestao.adotada ? (
          <p role="status">Revisão adotada na análise financeira.</p>
        ) : (
          <div className={styles.tableWrap}>
            <table>
              <thead><tr><th>Premissa</th><th>Atual</th><th>Sugerida</th></tr></thead>
              <tbody>
                {valores.map(([campo, valor]) => (
                  <tr key={campo}>
                    <th scope="row">{labels[campo] || campo}</th>
                    <td>{formatarValor(campo, analise.inputs?.[campo])}</td>
                    <td>{valor === null ? "Não apurado · manter atual" : formatarValor(campo, valor)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {sugestao.avisos.length > 0 ? (
          <ul className={styles.premisesNotice}>
            {sugestao.avisos.map(({ cenario, campo, informado, calculado }) => {
              const roi = campo === "roi_percentual";
              const formatar = roi ? formatarPercentual : formatarMoeda;
              return (
                <li key={`${cenario}:${campo}`}>
                  Cenário {cenario} · {roi ? "ROI do Funil antes do IR" : "Lance máximo para ROI de 40%"}.
                  Informado {formatar(informado)}, recalculado {formatar(calculado)}.
                </li>
              );
            })}
          </ul>
        ) : null}
        {!sugestao.adotada && onAdotar && valores.some(([, valor]) => valor !== null) ? (
          confirmando ? (
            <div>
              <p>Os valores sugeridos substituirão os campos apurados. A versão anterior ficará no histórico.</p>
              <button className={styles.button} type="button" disabled={salvando} onClick={adotar}>
                {salvando ? "Adotando…" : "Confirmar adoção"}
              </button>
              <button className={styles.button} type="button" disabled={salvando} onClick={() => setConfirmando(false)}>Cancelar</button>
            </div>
          ) : (
            <button className={styles.button} type="button" onClick={() => setConfirmando(true)}>Adotar premissas sugeridas</button>
          )
        ) : null}
        {erro ? <p role="alert">{erro}</p> : null}
      </div>
    </details>
  );
}
