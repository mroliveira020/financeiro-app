BEGIN;

CREATE TABLE public.imoveis_ai_premissas (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    numero_bem text NOT NULL CHECK (btrim(numero_bem) <> ''),
    revisao integer NOT NULL CHECK (revisao > 0),
    schema_versao integer NOT NULL CHECK (schema_versao > 0),
    avaliacao_publicada_em timestamptz NOT NULL,
    origem text NOT NULL CHECK (origem IN ('funil_conversa', 'motor_automatico')),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    hash_conteudo text NOT NULL CHECK (hash_conteudo ~ '^[0-9a-f]{64}$'),
    criado_em timestamptz NOT NULL DEFAULT now(),
    UNIQUE (numero_bem, revisao),
    UNIQUE (numero_bem, hash_conteudo)
);

ALTER TABLE public.imoveis_selecionados_analise
    ADD COLUMN itbi_base_calculo numeric CHECK (itbi_base_calculo >= 0),
    ADD COLUMN outros_custos jsonb NOT NULL DEFAULT '[]'::jsonb
        CHECK (jsonb_typeof(outros_custos) = 'array'),
    ADD COLUMN premissas_ai_id uuid REFERENCES public.imoveis_ai_premissas(id);

CREATE TABLE public.imoveis_analise_historico_premissas (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    numero_bem text NOT NULL,
    premissas_ai_id uuid NOT NULL REFERENCES public.imoveis_ai_premissas(id),
    premissas_anteriores jsonb NOT NULL CHECK (jsonb_typeof(premissas_anteriores) = 'object'),
    adotado_por integer NOT NULL,
    adotado_em timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX imoveis_analise_historico_premissas_imovel_idx
    ON public.imoveis_analise_historico_premissas (numero_bem, adotado_em DESC);

ALTER TABLE public.imoveis_ai_premissas ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.imoveis_analise_historico_premissas ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.imoveis_ai_premissas FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL ON public.imoveis_analise_historico_premissas FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON public.imoveis_ai_premissas TO service_role;

COMMIT;
