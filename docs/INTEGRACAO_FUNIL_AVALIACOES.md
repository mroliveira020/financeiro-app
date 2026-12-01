# Integração do Funil com o portal

O Funil Leilão já publica manualmente avaliações e matrículas em `imoveis_selecionados_ai_analise`, tarefas em `portal_tarefas` e capturas por UF em `prospeccao_capturas` e seus itens. A ficha é acessível para imóveis presentes na base de Prospecção, conforme as permissões do portal. O Evernote guarda a nota e seus anexos. A publicação da avaliação mantém as premissas manuais em `imoveis_selecionados_analise`.

## Impacto nos cards relacionados

| Cards | Consequência para o portal |
| --- | --- |
| IA-R01, IA-R06 | Ler `analise_texto` como Markdown. Usar `##` nas seções e `###` nos subtítulos. Aceitar tabelas, listas e links e preservar textos sem cabeçalho. Manter `matricula_texto` em seu campo próprio. |
| IA-R02, IA-R03 | Definir com o agente de coleta um contrato estruturado para evidências, insumos e cenários auditáveis. A avaliação em Markdown continua disponível para leitura. |
| IA-R07, IA-R08 | Distinguir a avaliação atual das mensagens de comunicação. O fluxo atual preserva a avaliação anterior em `historico_chat`. Para importações e arquivos, especificar identificação estável da revisão, origem e data da publicação. |
| IA-R09, UX-R09, UX-R11 | Exibir as tarefas já publicadas, incluindo descrições em várias linhas. A geração por intenção de participação precisa associar as tarefas ao imóvel e evitar duplicação em reenvios. |
| IA-R06 | Vincular a avaliação e seu PDF à mesma revisão. O PDF do Funil fica em uma nota privada do Evernote, cujo link consta na avaliação. |

## Data e origem das premissas

O GET de `/prospeccoes/{capturados|selecionados}/<numero_bem>/analise` retorna a data em `meta.avaliacao_ia_atualizada_em` (ISO 8601 ou `null`). Com uma revisão estruturada, usa `imoveis_ai_premissas.avaliacao_publicada_em`. Para avaliações anteriores ao contrato, usa a data de atualização da linha que guarda o texto.

O agente de coleta publica em `imoveis_ai_premissas` (contrato v1 aprovado no card `f20bb390`). Revisão e hash são únicos por imóvel. A maior revisão aparece em `meta.sugestao_premissas`. A ficha compara o cenário de referência com os valores da análise e avisa sobre resultados informados que diferem do recálculo do Funil por mais de 1 ponto percentual de ROI pré-IR ou R$ 500 no lance para ROI de 40%. A viabilidade do portal continua com suas próprias fórmulas.

A adoção usa o PUT da mesma rota com `{"adotar_premissas":{"id":"uuid-da-revisão","versao_manual":"updated_at-da-análise"}}`. Envie `null` em `versao_manual` para imóvel sem análise salva. A API valida a revisão atual e a versão manual, responde 409 se uma delas mudou e exige a mesma permissão de escrita da análise normal. Campos omitidos e `null` preservam os valores atuais. Zero confirmado é aplicado. A versão anterior fica em `imoveis_analise_historico_premissas`, na mesma transação em que a adoção atualiza a análise e grava seu autor.
