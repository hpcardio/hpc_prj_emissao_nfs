"""Empenho, NFS-e e comprovante de pagamento dos processos do IPM no SPU.

Alimenta o "Fluxo do recebimento" do Receita Certa. É acionada pela DAG
``extracao_processos_virtuais_spu``, logo depois dos relatórios, e aproveita a
sessão que o operador já autenticou: só pede um novo reCAPTCHA se a sessão
tiver expirado. Execução manual de processos específicos:
``{"numero_processos": ["P000000/2026"]}``.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pendulum
from airflow.decorators import dag, task
from airflow.exceptions import AirflowFailException
from airflow.operators.python import get_current_context
from airflow.providers.postgres.hooks.postgres import PostgresHook

from nfs_fortaleza.spu_auth import SpuInteractiveAuthError, renew_spu_session
from nfs_fortaleza.spu_config import load_spu_settings
from nfs_fortaleza.spu_extraction import SpuExtractionPayload
from nfs_fortaleza.spu_financeiro_load import extrair_documentos_financeiros
from nfs_fortaleza.spu_portal import SpuSessionExpiredError

POSTGRES_CONN_ID = os.getenv(
    "SPU_POSTGRES_CONN_ID",
    os.getenv("NFSE_POSTGRES_CONN_ID", "postgres_prontocardio"),
)
POSTGRES_SCHEMA = os.getenv("POSTGRES_SCHEMA", "api_prontocardio")
DOWNLOADS_DIR = Path(os.getenv("SPU_DOWNLOADS_DIR", "/usr/local/airflow/data/spu"))


@dag(
    dag_id="extracao_documentos_financeiros_spu",
    description=(
        "Lê no SPU a nota de empenho, a NFS-e e o comprovante de pagamento "
        "dos processos de contas médicas do IPM."
    ),
    schedule=None,
    start_date=pendulum.datetime(2026, 1, 1, tz="America/Fortaleza"),
    catchup=False,
    max_active_runs=1,
    default_args={
        "owner": "airflow",
        "depends_on_past": False,
        "retries": 1,
        "retry_delay": timedelta(minutes=15),
        "execution_timeout": timedelta(hours=4),
    },
    tags=["spu", "ipm", "empenho", "nfse", "pagamento", "contas-a-receber"],
)
def extracao_documentos_financeiros_spu():
    @task(task_id="extrair_documentos", pool="nfse_portal")
    def extrair_documentos() -> dict[str, object]:
        context = get_current_context()
        payload = SpuExtractionPayload.from_mapping(context["dag_run"].conf)
        hook = PostgresHook(postgres_conn_id=POSTGRES_CONN_ID)
        os.environ["DATABASE_URL"] = hook.get_uri()
        os.environ["POSTGRES_SCHEMA"] = POSTGRES_SCHEMA
        settings = load_spu_settings()

        def extrair() -> dict[str, object]:
            return extrair_documentos_financeiros(
                settings, payload.numero_processos, downloads_dir=DOWNLOADS_DIR
            )

        try:
            return extrair()
        except SpuSessionExpiredError as expirada:
            if not settings.auto_renew_session:
                raise AirflowFailException(str(expirada)) from expirada
            instancia = context["task_instance"]
            try:
                renew_spu_session(
                    settings,
                    challenge_metadata={
                        "dag_id": instancia.dag_id,
                        "run_id": context["dag_run"].run_id,
                        "task_id": instancia.task_id,
                    },
                )
            except SpuInteractiveAuthError as erro:
                raise AirflowFailException(str(erro)) from erro
            return extrair()

    extrair_documentos()


dag = extracao_documentos_financeiros_spu()
