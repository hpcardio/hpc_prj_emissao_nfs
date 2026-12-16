"""Documentos financeiros do IPM no SPU (dados fictícios)."""

from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from nfs_fortaleza import spu_financeiro_load as carga
from nfs_fortaleza.spu_financeiro import (
    COMPROVANTE_PAGAMENTO,
    NFS_E,
    NOTA_EMPENHO,
    classificar,
    documento_de_interesse,
    empenho_do_nome,
    ler_documento,
)
from nfs_fortaleza.spu_portal import (
    SpuDocument,
    SpuMaterializedTreeUnavailable,
    SpuPortalClient,
    SpuProcessSummary,
    SpuSessionExpiredError,
)

EMPENHO = """GRPFOR - Financeiro Contábil
NOTA DE EMPENHO
DADOS DA UNIDADE ORÇAMENTÁRIA Exercício: 2030 Nº: 1234
ELEMENTO DA DESPESA: 339039 - SERVICOS DATA DO EMPENHO: 13/11/2030
ESPÉCIE DO EMPENHO: O - ORDINÁRIO FONTE RECURSO:
Nº DO PROCESSO:
1 SERVIÇOS DE PESSOA JURÍDICA - 1.0 1.000,50 1.000,50
SALDO ANTERIOR: 9.000,00 VALOR EMPENHADO: 1.000,50 VALOR DISPONÍVEL: 7.999,50
"""
NOTA = """DANFSe v2.0 Município: FORTALEZA/CE
CHAVE DE ACESSO DA NFS-E
00000000000000000000000000000000000000000000000001
NÚMERO DA NFS-E COMPETÊNCIA DA NFS-E DATA E HORA DA EMISSÃO DA NFS-E
55501 01/11/2030 14/11/2030 11:44:01
Descrição do Serviço
EMPENHO 1234
VALOR TOTAL DA NFS-E VALOR DA OPERAÇÃO/SERVIÇO Desconto Incondicionado
R$ 1.000,50 - -
Total das Retenções (ISSQN/Federais) VALOR LÍQUIDO DA NFS-e Total do IBS/CBS
R$ 42,02 R$ 958,48 R$ 3,88 R$ 962,36
"""
COMPROVANTE = """PREFEITURA MUNICIPAL DE FORTALEZA
COMPROVANTE DE PAGAMENTO
CLIENTE: 00000 - INSTITUTO FICTICIO ORDEM DE CREDITO: 2030/00099
BANCO: 000 AGENCIA: 0001 CONTA CORRENTE/POUPANÇA: 1-1
ORDEM BANCÁRIA:7654321 LOTE: 668 EXERCÍCIO: 2030
PROCESSO: P000001/2030 EMPENHO:1234 COTA: 001 DATA LIQUIDACAO:16/11/2030 DATA PAGAMENTO:17/11/2030
VALOR BRUTO: R$ 1.000,50
Cod. Desc. Descrição Dep Aliquota Vl. Desconto
12005 IRRF (PJ) - DESCONTO PESSOA JURIDICA 0.0 12,01
2017 ISS - PRESTACAO DE SERVICO 0.0 30,01
"""


def test_nota_de_empenho():
    campos = ler_documento("ipm/nuexo", "EMP 1234", EMPENHO)
    assert campos["tipo_documento"] == NOTA_EMPENHO
    assert (campos["exercicio"], campos["numero_empenho"]) == (2030, "1234")
    assert campos["data_empenho"] == date(2030, 11, 13)
    assert campos["valor"] == Decimal("1000.50")
    assert campos["campos_ausentes"] == []


def test_nfse_anexada():
    campos = ler_documento("ipm/nuexo", "55501 IPM EMP 1234", NOTA)
    assert campos["tipo_documento"] == NFS_E
    assert campos["numero_nfse"] == "55501"
    assert campos["data_emissao_nfse"] == date(2030, 11, 14)
    assert campos["numero_empenho"] == "1234"
    assert campos["valor"] == Decimal("1000.50")
    assert campos["valor_liquido"] == Decimal("958.48")


def test_comprovante_de_pagamento():
    campos = ler_documento("ipm/nutes", "P000001.2030.COMP.PGTO", COMPROVANTE)
    assert campos["tipo_documento"] == COMPROVANTE_PAGAMENTO
    assert campos["processo_no_documento"] == "P000001/2030"
    assert campos["numero_empenho"] == "1234"
    assert campos["cota_empenho"] == "001"
    assert campos["ordem_credito"] == "2030/00099"
    assert campos["ordem_bancaria"] == "7654321"
    assert campos["data_liquidacao"] == date(2030, 11, 16)
    assert campos["data_pagamento"] == date(2030, 11, 17)
    assert campos["valor"] == Decimal("1000.50")
    assert campos["valor_descontos"] == Decimal("42.02")
    assert campos["valor_liquido"] == Decimal("958.48")
    assert [d["codigo"] for d in campos["descontos"]] == ["12005", "2017"]
    assert campos["descontos"][1]["descricao"] == "ISS - PRESTACAO DE SERVICO"


def test_pdf_sem_texto_vale_pelo_nome():
    assert classificar("ipm/nutes", "P1.2030.COMP.PGTO", "") == COMPROVANTE_PAGAMENTO
    assert classificar("ipm/nuexo", "EMP 1234", "\n") == NOTA_EMPENHO
    assert classificar("ipm/nuexo", "55501 IPM EMP 1234", "") == NFS_E
    campos = ler_documento("ipm/nuexo", "EMP 1234", "")
    assert campos["numero_empenho"] == "1234"
    assert campos["campos_ausentes"] == ["exercicio", "data_empenho", "valor"]


def test_documento_de_outro_assunto_nao_vira_pagamento():
    assert ler_documento("ipm/nutes", "DESPACHO", "De acordo com o pagamento") is None
    assert ler_documento("ipm/gefin", "X", COMPROVANTE) is None


@pytest.mark.parametrize(
    "nome",
    ["CAPA", "ESTADUAL 07.12.30", "FEDERAL 1", "FGTS 1", "MUNICIPAL 1",
     "TRABALHISTA 1", "PRIMEIRO TERMO ADITIVO N", "Certidão"],
)
def test_anexos_de_rotina_nao_sao_baixados(nome):
    assert not documento_de_interesse("ipm/nuexo", nome)
    assert documento_de_interesse("ipm/nuexo", "EMP 1234")
    assert documento_de_interesse("ipm/nutes", "P1.2030.COMP.PGTO")
    assert not documento_de_interesse("ipm/gefin", "EMP 1234")


def test_empenho_no_nome_do_arquivo():
    assert empenho_do_nome("3114-EMPENHO") == "3114"
    assert empenho_do_nome("EMP 7649 P0000012030") == "7649"
    assert empenho_do_nome("NF 55501") is None


def processo(numero="P000001/2030", status="TRAMITANDO", url="https://x/ver"):
    return SpuProcessSummary(numero, status, "PAGAMENTO DE CONTAS MÉDICAS", None, None, url)


def test_cliente_baixa_so_os_documentos_novos_mesmo_tramitando(monkeypatch):
    arvore = {"processo": {
        "numeroAno": "P000001_2030", "previewPath": "/v2/__ITEM_ID__",
        "itens": {"setores": [
            {"setor": "IPM/NUEXO", "documentos": [
                {"id": 1, "nome": "CAPA"}, {"id": 2, "nome": "EMP 1234"}]},
            {"setor": "IPM/NUEXO", "documentos": [{"id": 3, "nome": "55501 IPM"}]},
            {"setor": "IPM/GEFIN", "documentos": [{"id": 4, "nome": "LIQ"}]},
            {"setor": "IPM/NUTES", "documentos": [{"id": 5, "nome": "P1.COMP.PGTO"}]},
        ]}}}
    cliente = SpuPortalClient(SimpleNamespace(), downloads_dir=Path("/nao-usado"))
    monkeypatch.setattr(cliente, "_require_page", lambda: None)
    monkeypatch.setattr(cliente, "_open_folder_tree", lambda _p, _x: arvore)
    monkeypatch.setattr(
        cliente, "_download_pdf", lambda _p, **k: Path(k["document_id"])
    )
    baixados = cliente.download_financial_documents(
        processo(), loaded_document_ids=frozenset({"2"})
    )
    assert [d.document_id for d in baixados] == ["3", "5"]


class ClienteFalso:
    """Portal de mentira: cada processo devolve documentos ou levanta erro."""

    respostas: dict = {}
    buscas: list = []

    def __init__(self, *_a, **_k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return None

    def search_process(self, numero):
        self.buscas.append(numero)
        return processo(numero)

    def download_financial_documents(self, item, *, loaded_document_ids):
        resposta = self.respostas[item.numero_processo]
        if isinstance(resposta, Exception):
            raise resposta
        return resposta


@pytest.fixture
def ambiente(monkeypatch):
    class Conexao(nullcontext):
        def close(self):
            pass

    registro = SimpleNamespace(gravados=[], leituras=[], processos=[])
    ClienteFalso.buscas = []
    monkeypatch.setattr(carga.psycopg2, "connect", lambda _u: Conexao())
    monkeypatch.setattr(carga, "SpuPortalClient", ClienteFalso)
    monkeypatch.setattr(carga, "garantir_tabelas", lambda *_: None)
    monkeypatch.setattr(carga, "documentos_ja_lidos", lambda *_: frozenset())
    monkeypatch.setattr(carga, "processos_a_ler", lambda *_: registro.processos)
    monkeypatch.setattr(
        carga, "_extract_pdf_pages", lambda p: [(1, [], Path(p).name)]
    )
    monkeypatch.setattr(
        carga, "gravar_documentos", lambda _c, _s, linhas: registro.gravados.extend(linhas)
    )
    monkeypatch.setattr(
        carga, "registrar_leitura",
        lambda _c, _s, p, obs=None: registro.leituras.append((p.numero_processo, obs)),
    )
    return registro


def extrair():
    return carga.extrair_documentos_financeiros(
        SimpleNamespace(postgres_schema="s", database_url="x"), downloads_dir=Path("x")
    )


def doc(numero, setor, nome, texto):
    return SpuDocument(numero, setor, f"{numero}-{nome}", nome, Path(texto))


def test_carga_grava_por_processo_e_segue_apos_falha(ambiente):
    ambiente.processos = [
        processo("P000001/2030"), processo("P000002/2030"),
        processo("P000003/2030"), processo("P000004/2030", url=None),
    ]
    ClienteFalso.respostas = {
        "P000001/2030": (
            doc("P000001/2030", "IPM/NUEXO", "EMP 1", "NOTA DE EMPENHO"),
            doc("P000001/2030", "IPM/NUEXO", "OFICIO", "outro assunto"),
        ),
        "P000002/2030": RuntimeError("HTTP 500"),
        "P000003/2030": SpuMaterializedTreeUnavailable("sem árvore"),
        "P000004/2030": (),
    }
    resumo = extrair()
    assert resumo["documentos"] == {NOTA_EMPENHO: 1}
    assert resumo["com_erro"] == ["P000002/2030"]
    assert resumo["sem_visualizacao"] == ["P000003/2030"]
    assert ambiente.leituras == [
        ("P000001/2030", "Documentos sem tipo: OFICIO"),
        ("P000003/2030", "sem árvore"),
        ("P000004/2030", None),
    ]
    # Processo sem o link salvo: o card é consultado de novo.
    assert ClienteFalso.buscas == ["P000004/2030"]


def test_sessao_expirada_interrompe_para_renovar(ambiente):
    ambiente.processos = [processo()]
    ClienteFalso.respostas = {"P000001/2030": SpuSessionExpiredError("expirou")}
    with pytest.raises(SpuSessionExpiredError):
        extrair()
    assert ambiente.leituras == []


def test_todos_com_falha_acusa_erro(ambiente):
    ambiente.processos = [processo()]
    ClienteFalso.respostas = {"P000001/2030": RuntimeError("HTTP 500")}
    with pytest.raises(carga.SpuFinanceiroError, match="HTTP 500"):
        extrair()
