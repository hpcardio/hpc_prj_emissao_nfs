"""Leitura e carga dos documentos financeiros do IPM (SPU -> PostgreSQL).

Duas tabelas próprias, lidas pelo "Fluxo do recebimento" do Receita Certa:

* ``documentos_financeiros_ipm``: um registro por documento (empenho, NFS-e e
  comprovante de pagamento), com ``documento_id`` do SPU como chave;
* ``documentos_financeiros_ipm_leituras``: controle de cada processo, para não
  reabrir no portal o que já terminou.

Cada processo é gravado assim que é lido: se a sessão do SPU cair no meio, a
próxima execução continua de onde parou.
"""

from __future__ import annotations

import logging
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg2
from psycopg2 import sql
from psycopg2.extras import Json

from nfs_fortaleza.spu_config import SpuSettings
from nfs_fortaleza.spu_financeiro import COMPROVANTE_PAGAMENTO, ler_documento
from nfs_fortaleza.spu_pdf import _extract_pdf_pages
from nfs_fortaleza.spu_portal import (
    SpuDocument,
    SpuMaterializedTreeUnavailable,
    SpuPortalClient,
    SpuProcessSummary,
    SpuSessionExpiredError,
    canonical_spu_sector,
)
from nfs_fortaleza.spu_resources import PROCESS_TABLE_NAME

LOGGER = logging.getLogger(__name__)

TABELA_DOCUMENTOS = "documentos_financeiros_ipm"
TABELA_LEITURAS = "documentos_financeiros_ipm_leituras"
# Processo finalizado sem comprovante: quantas vezes reabrir até desistir.
MAXIMO_LEITURAS_FINALIZADO = 3
ANO_INICIAL = 2025

COLUNAS = (
    ("documento_id", "text PRIMARY KEY"),
    ("numero_processo", "text NOT NULL"),
    ("tipo_documento", "text NOT NULL"),
    ("setor", "text NOT NULL"),
    ("documento_nome", "text NOT NULL"),
    ("exercicio", "integer"),
    ("numero_empenho", "text"),
    ("cota_empenho", "text"),
    ("especie_empenho", "text"),
    ("data_empenho", "date"),
    ("numero_nfse", "text"),
    ("chave_acesso_nfse", "text"),
    ("data_emissao_nfse", "date"),
    ("processo_no_documento", "text"),
    ("ordem_credito", "text"),
    ("ordem_bancaria", "text"),
    ("lote", "text"),
    ("data_liquidacao", "date"),
    ("data_pagamento", "date"),
    ("valor", "numeric(18,2)"),
    ("valor_descontos", "numeric(18,2)"),
    ("valor_liquido", "numeric(18,2)"),
    ("descontos", "jsonb"),
    ("campos_ausentes", "jsonb NOT NULL"),
)


class SpuFinanceiroError(RuntimeError):
    """Todos os processos da execução falharam."""


def garantir_tabelas(conexao, schema: str) -> None:
    documentos = sql.Identifier(schema, TABELA_DOCUMENTOS)
    colunas = sql.SQL(", ").join(
        sql.SQL("{} {}").format(sql.Identifier(nome), sql.SQL(tipo))
        for nome, tipo in COLUNAS
    )
    with conexao.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS {} ({}, "
                "primeira_extracao_em timestamptz NOT NULL DEFAULT now(), "
                "extraido_em timestamptz NOT NULL DEFAULT now())"
            ).format(documentos, colunas)
        )
        cursor.execute(
            sql.SQL(
                "CREATE INDEX IF NOT EXISTS {} ON {} "
                "(numero_processo, tipo_documento)"
            ).format(
                sql.Identifier(f"{TABELA_DOCUMENTOS}_processo"), documentos
            )
        )
        cursor.execute(
            sql.SQL(
                "CREATE TABLE IF NOT EXISTS {} ("
                "numero_processo text PRIMARY KEY, "
                "status_processo text NOT NULL, "
                "leituras integer NOT NULL DEFAULT 1, "
                "concluido boolean NOT NULL DEFAULT false, "
                "observacao text, "
                "lido_em timestamptz NOT NULL DEFAULT now())"
            ).format(sql.Identifier(schema, TABELA_LEITURAS))
        )


def processos_a_ler(
    conexao, schema: str, numeros: tuple[str, ...] = ()
) -> list[SpuProcessSummary]:
    """Processos de pagamento de contas médicas que ainda podem mudar.

    Os TRAMITANDO voltam em toda execução. Os FINALIZADOS, só até o comprovante
    ser lido (ou ``MAXIMO_LEITURAS_FINALIZADO``); se o processo for
    desarquivado e mudar de status, volta a ser lido. ``numeros`` (execução
    manual) ignora esse controle.
    """
    filtro = (
        sql.SQL("p.numero_processo = ANY(%(numeros)s)")
        if numeros
        else sql.SQL(
            "p.tipo_processo_assunto ILIKE '%%PAGAMENTO DE CONTAS M%%' "
            "AND p.tipo_processo_assunto NOT ILIKE '%%REVIS%%' "
            "AND UPPER(BTRIM(p.status_processo)) IN "
            "('FINALIZADO', 'TRAMITANDO', 'DESARQUIVADO') "
            "AND split_part(p.numero_processo, '/', 2) ~ '^[0-9]{{4}}$' "
            "AND split_part(p.numero_processo, '/', 2)::int >= %(ano)s "
            "AND (l.numero_processo IS NULL OR NOT l.concluido "
            "OR l.status_processo <> UPPER(BTRIM(p.status_processo)))"
        ).format()
    )
    consulta = sql.SQL(
        "SELECT p.numero_processo, UPPER(BTRIM(p.status_processo)), "
        "p.tipo_processo_assunto, p.data_abertura, p.motivo_finalizacao, "
        "p.url_visualizacao FROM {} p LEFT JOIN {} l USING (numero_processo) "
        "WHERE {} ORDER BY p.data_abertura DESC NULLS LAST, p.numero_processo"
    ).format(
        sql.Identifier(schema, PROCESS_TABLE_NAME),
        sql.Identifier(schema, TABELA_LEITURAS),
        filtro,
    )
    with conexao.cursor() as cursor:
        cursor.execute(consulta, {"numeros": list(numeros), "ano": ANO_INICIAL})
        return [SpuProcessSummary(*linha) for linha in cursor.fetchall()]


def documentos_ja_lidos(conexao, schema: str) -> frozenset[str]:
    """Documentos completos; os com campos ausentes são lidos de novo."""
    with conexao.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "SELECT documento_id FROM {} "
                "WHERE jsonb_array_length(campos_ausentes) = 0"
            ).format(sql.Identifier(schema, TABELA_DOCUMENTOS))
        )
        return frozenset(str(linha[0]) for linha in cursor.fetchall())


def linha_do_documento(documento: SpuDocument) -> dict[str, Any] | None:
    texto = "\n".join(pagina for _, _, pagina in _extract_pdf_pages(documento.path))
    campos = ler_documento(
        canonical_spu_sector(documento.setor), documento.nome, texto
    )
    if campos is None:
        return None
    no_documento = campos.get("processo_no_documento")
    if no_documento and no_documento != documento.numero_processo:
        LOGGER.warning(
            "SPU financeiro: documento %s anexado em %s cita o processo %s.",
            documento.nome,
            documento.numero_processo,
            no_documento,
        )
    return campos | {
        "documento_id": documento.document_id,
        "numero_processo": documento.numero_processo,
        "setor": documento.setor,
        "documento_nome": documento.nome,
    }


def gravar_documentos(conexao, schema: str, linhas: list[dict[str, Any]]) -> None:
    nomes = [nome for nome, _ in COLUNAS]
    comando = sql.SQL(
        "INSERT INTO {} ({}) VALUES ({}) ON CONFLICT (documento_id) "
        "DO UPDATE SET {}, extraido_em = now()"
    ).format(
        sql.Identifier(schema, TABELA_DOCUMENTOS),
        sql.SQL(", ").join(map(sql.Identifier, nomes)),
        sql.SQL(", ").join([sql.Placeholder()] * len(nomes)),
        sql.SQL(", ").join(
            sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(nome))
            for nome in nomes
            if nome != "documento_id"
        ),
    )
    with conexao.cursor() as cursor:
        for linha in linhas:
            cursor.execute(
                comando,
                [
                    Json(linha.get(nome))
                    if nome in {"descontos", "campos_ausentes"}
                    and linha.get(nome) is not None
                    else linha.get(nome)
                    for nome in nomes
                ],
            )


def registrar_leitura(
    conexao,
    schema: str,
    processo: SpuProcessSummary,
    observacao: str | None = None,
) -> None:
    """Conta a leitura e marca como concluído o processo que não muda mais."""
    with conexao.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "INSERT INTO {leituras} AS l "
                "(numero_processo, status_processo, observacao, concluido) "
                "VALUES (%(numero)s, %(status)s, %(obs)s, "
                "%(status)s = 'FINALIZADO' AND EXISTS ({pago})) "
                "ON CONFLICT (numero_processo) DO UPDATE SET "
                "leituras = CASE WHEN l.status_processo = EXCLUDED.status_processo "
                "THEN l.leituras + 1 ELSE 1 END, "
                "concluido = EXCLUDED.concluido OR ("
                "EXCLUDED.status_processo = 'FINALIZADO' "
                "AND l.status_processo = EXCLUDED.status_processo "
                "AND l.leituras + 1 >= %(maximo)s), "
                "status_processo = EXCLUDED.status_processo, "
                "observacao = EXCLUDED.observacao, lido_em = now()"
            ).format(
                leituras=sql.Identifier(schema, TABELA_LEITURAS),
                pago=sql.SQL(
                    "SELECT 1 FROM {} d WHERE d.numero_processo = %(numero)s "
                    "AND d.tipo_documento = %(comprovante)s"
                ).format(sql.Identifier(schema, TABELA_DOCUMENTOS)),
            ),
            {
                "numero": processo.numero_processo,
                "status": processo.status_processo.strip().upper(),
                "obs": observacao,
                "comprovante": COMPROVANTE_PAGAMENTO,
                "maximo": MAXIMO_LEITURAS_FINALIZADO,
            },
        )


def extrair_documentos_financeiros(
    settings: SpuSettings,
    numeros: tuple[str, ...] = (),
    *,
    downloads_dir: Path,
) -> dict[str, Any]:
    inicio = datetime.now(timezone.utc)
    schema = settings.postgres_schema
    gravados: Counter[str] = Counter()
    sem_arvore: list[str] = []
    falhas: dict[str, str] = {}
    lidos = 0
    with closing(psycopg2.connect(settings.database_url)) as conexao:
        with conexao:
            garantir_tabelas(conexao, schema)
        with conexao:
            processos = processos_a_ler(conexao, schema, numeros)
            ja_lidos = (
                frozenset() if numeros else documentos_ja_lidos(conexao, schema)
            )
        if not processos:
            LOGGER.info("SPU financeiro: nenhum processo a ler.")
            return {"processos": 0}
        with SpuPortalClient(settings, downloads_dir=downloads_dir) as cliente:
            for indice, processo in enumerate(processos, start=1):
                numero = processo.numero_processo
                observacao = None
                try:
                    if not processo.url_visualizacao:
                        # O botão aparece depois: confere o card atual.
                        processo = cliente.search_process(numero) or processo
                    linhas, desconhecidos = [], []
                    for documento in cliente.download_financial_documents(
                        processo, loaded_document_ids=ja_lidos
                    ):
                        linha = linha_do_documento(documento)
                        if linha is None:
                            desconhecidos.append(documento.nome)
                            continue
                        if linha["campos_ausentes"]:
                            LOGGER.warning(
                                "SPU financeiro: %s/%s sem os campos %s.",
                                numero,
                                documento.nome,
                                ", ".join(linha["campos_ausentes"]),
                            )
                        linhas.append(linha)
                    if desconhecidos:
                        observacao = "Documentos sem tipo: " + ", ".join(
                            desconhecidos
                        )
                    with conexao:
                        gravar_documentos(conexao, schema, linhas)
                        registrar_leitura(conexao, schema, processo, observacao)
                    gravados.update(linha["tipo_documento"] for linha in linhas)
                    lidos += 1
                    LOGGER.info(
                        "SPU financeiro: %s (%s/%s, %s): %s documento(s) novo(s).",
                        numero,
                        indice,
                        len(processos),
                        processo.status_processo,
                        len(linhas),
                    )
                except SpuMaterializedTreeUnavailable as exc:
                    sem_arvore.append(numero)
                    with conexao:
                        registrar_leitura(conexao, schema, processo, str(exc))
                except SpuSessionExpiredError:
                    raise
                except Exception as exc:
                    LOGGER.exception("SPU financeiro: falha em %s.", numero)
                    falhas[numero] = str(exc)
    if falhas and not lidos:
        raise SpuFinanceiroError(
            "Nenhum processo foi lido: "
            + "; ".join(f"{n}: {m}" for n, m in falhas.items())
        )
    resumo = {
        "processos": len(processos),
        "lidos": lidos,
        "documentos": dict(gravados),
        "sem_visualizacao": sem_arvore,
        "com_erro": sorted(falhas),
        "duracao_segundos": round(
            (datetime.now(timezone.utc) - inicio).total_seconds()
        ),
    }
    LOGGER.info("SPU financeiro concluído: %s", resumo)
    return resumo
