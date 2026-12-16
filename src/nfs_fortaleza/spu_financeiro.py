"""Documentos financeiros dos processos do IPM no SPU.

Três documentos contam em que ponto do recebimento está o processo:

* ``NOTA_EMPENHO`` (IPM/NUEXO): o IPM pediu a NFS ao hospital;
* ``NFS_E`` (IPM/NUEXO): a nota emitida foi anexada ao processo;
* ``COMPROVANTE_PAGAMENTO`` (IPM/NUTES): o IPM pagou.

Aqui ficam só as regras puras (texto do PDF -> campos). O texto manda na
classificação; o nome do arquivo é usado quando o PDF não tem texto (imagem),
para que o documento conte no fluxo mesmo sem os valores.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

NOTA_EMPENHO = "NOTA_EMPENHO"
NFS_E = "NFS_E"
COMPROVANTE_PAGAMENTO = "COMPROVANTE_PAGAMENTO"

SETOR_NUEXO = "ipm/nuexo"
SETOR_NUTES = "ipm/nutes"
SETORES_FINANCEIROS = frozenset({SETOR_NUEXO, SETOR_NUTES})

# Anexos de rotina desses setores que não interessam ao recebimento.
_NOME_IGNORADO = re.compile(
    r"^(?:capa|resumo|despacho|estadual|federal|municipal|trabalhista|fgts|"
    r"crf|cnd|certid)|termo_?\s*aditivo|certidao|certidoes|regularidade"
)

CAMPOS_ESSENCIAIS = {
    NOTA_EMPENHO: ("numero_empenho", "exercicio", "data_empenho", "valor"),
    NFS_E: ("numero_nfse", "data_emissao_nfse", "valor"),
    COMPROVANTE_PAGAMENTO: (
        "numero_empenho",
        "exercicio",
        "data_pagamento",
        "valor",
    ),
}

_VALOR = r"(?:R\$\s*)?(\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2})"
_DATA = r"(\d{2}/\d{2}/\d{4})"


def _dobrar(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto or "")
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def documento_de_interesse(setor: str, nome: str) -> bool:
    """O documento do setor (já normalizado) deve ser baixado?"""
    if setor not in SETORES_FINANCEIROS:
        return False
    return not _NOME_IGNORADO.search(_dobrar(nome).strip().lower())


def classificar(setor: str, nome: str, texto: str) -> str | None:
    conteudo = _dobrar(texto).upper()
    rotulo = _dobrar(nome).upper()
    if setor == SETOR_NUTES:
        if "COMPROVANTE DE PAGAMENTO" in conteudo:
            return COMPROVANTE_PAGAMENTO
        if not conteudo.strip() and re.search(
            r"COMP\w*[\s._-]*(?:DE[\s._-]*)?(?:PGTO|PAG)", rotulo
        ):
            return COMPROVANTE_PAGAMENTO
        return None
    if setor != SETOR_NUEXO:
        return None
    if "NOTA DE EMPENHO" in conteudo:
        return NOTA_EMPENHO
    if re.search(r"CHAVE DE ACESSO DA NFS-?E|DANFSE|NOTA FISCAL", conteudo):
        return NFS_E
    if conteudo.strip():
        return None
    # PDF sem texto: "30254 IPM EMP 8889" é a nota; "EMP 8889", o empenho.
    if re.match(r"\s*(?:\d+-)?EMP(?:ENHO)?\b", rotulo):
        return NOTA_EMPENHO
    if re.match(r"\s*(?:NFS?-?E?\s*)?\d{4,}\b", rotulo):
        return NFS_E
    return None


def _buscar(padrao: str, texto: str) -> str | None:
    achado = re.search(padrao, texto, re.IGNORECASE | re.DOTALL)
    return achado.group(1).strip() if achado else None


def _valor(texto: str | None) -> Decimal | None:
    if not texto:
        return None
    try:
        return Decimal(texto.replace(".", "").replace(",", "."))
    except InvalidOperation:
        return None


def _data(texto: str | None) -> date | None:
    if not texto:
        return None
    try:
        return datetime.strptime(texto, "%d/%m/%Y").date()
    except ValueError:
        return None


def _numero(texto: str | None) -> str | None:
    digitos = re.sub(r"\D", "", texto or "").lstrip("0")
    return digitos or None


def _processo(texto: str | None) -> str | None:
    achado = re.search(r"\b(P?\d{5,})\s*[/_]\s*(\d{4})\b", texto or "", re.I)
    return f"{achado.group(1).upper()}/{achado.group(2)}" if achado else None


def empenho_do_nome(nome: str) -> str | None:
    """Número do empenho no nome do arquivo ("EMP 8889", "3114-EMPENHO")."""
    rotulo = _dobrar(nome).upper()
    return _numero(
        _buscar(r"EMP(?:ENHO)?\D{0,4}(\d{1,6})\b", rotulo)
        or _buscar(r"\b(\d{1,6})\s*-\s*EMPENHO\b", rotulo)
    )


def _ler_empenho(texto: str, nome: str) -> dict[str, Any]:
    exercicio = _buscar(r"Exercicio:\s*(\d{4})", texto)
    return {
        "exercicio": int(exercicio) if exercicio else None,
        "numero_empenho": _numero(
            _buscar(r"Exercicio:\s*\d{4}\s*N[^\d\s]{0,2}:\s*(\d+)", texto)
        )
        or empenho_do_nome(nome),
        "data_empenho": _data(_buscar(rf"DATA DO EMPENHO:\s*{_DATA}", texto)),
        "especie_empenho": _buscar(
            r"ESPECIE DO EMPENHO:\s*([A-Z]\s*-\s*[A-Z]+)", texto
        ),
        "valor": _valor(_buscar(rf"VALOR EMPENHADO:\s*{_VALOR}", texto)),
    }


def _ler_nfse(texto: str, nome: str) -> dict[str, Any]:
    # Cabeçalho do DANFSe: "30254 01/11/2026 13/11/2026 11:44:01".
    cabecalho = re.search(
        rf"NUMERO DA NFS-?E.*?\n\s*(\d+)\s+{_DATA}\s+{_DATA}",
        texto,
        re.IGNORECASE,
    )
    return {
        "numero_nfse": _numero(
            cabecalho.group(1)
            if cabecalho
            else _buscar(r"^\s*(?:NFS?-?E?\s*)?(\d{4,})\b", _dobrar(nome))
        ),
        "chave_acesso_nfse": _buscar(
            r"CHAVE DE ACESSO DA NFS-?E\s*(\d{50})\b", texto
        ),
        "data_emissao_nfse": _data(cabecalho.group(3)) if cabecalho else None,
        "numero_empenho": _numero(
            _buscar(r"\bEM\w{0,3}PENHO\D{0,6}(\d{1,6})\b", texto)
        )
        or empenho_do_nome(nome),
        "valor": _valor(
            _buscar(rf"VALOR TOTAL DA NFS-?E[^\n]*\n\s*{_VALOR}", texto)
        ),
        "valor_liquido": _valor(
            _buscar(
                r"VALOR LIQUIDO DA NFS-?E[^\n]*\n\s*(?:R\$\s*)?[\d.,]+\s+"
                + _VALOR,
                texto,
            )
        ),
    }


def _ler_comprovante(texto: str, nome: str) -> dict[str, Any]:
    exercicio = _buscar(r"EXERCICIO:\s*(\d{4})", texto)
    descontos = [
        {"codigo": codigo, "descricao": descricao.strip(), "valor": valor}
        for codigo, descricao, valor in re.findall(
            r"^\s*(\d{3,6})\s+(\D[^\n]*?)\s+\d+[.,]\d+\s+"
            r"(\d{1,3}(?:\.\d{3})*,\d{2})\s*$",
            texto,
            re.MULTILINE,
        )
    ]
    bruto = _valor(_buscar(rf"VALOR BRUTO:\s*{_VALOR}", texto))
    total_descontos = sum(
        (_valor(d["valor"]) or Decimal(0) for d in descontos), Decimal(0)
    )
    liquido = _valor(
        _buscar(rf"(?:VALOR|VL\.?)\s+LIQUIDO:?\s*{_VALOR}", texto)
    )
    if liquido is None and bruto is not None and descontos:
        liquido = bruto - total_descontos
    return {
        "processo_no_documento": _processo(
            _buscar(r"PROCESSO:\s*(P?\d{5,}\s*[/_]\s*\d{4})", texto)
        ),
        "exercicio": int(exercicio) if exercicio else None,
        "numero_empenho": _numero(_buscar(r"EMPENHO:\s*(\d+)", texto)),
        "cota_empenho": _buscar(r"\bCOTA:\s*(\d+)", texto),
        "ordem_credito": _buscar(r"ORDEM DE CREDITO:\s*(\d{4}/\d+)", texto),
        "ordem_bancaria": _buscar(r"ORDEM BANCARIA:\s*(\d+)", texto),
        "lote": _buscar(r"\bLOTE:\s*(\d+)", texto),
        "data_liquidacao": _data(
            _buscar(rf"DATA LIQUIDACAO:\s*{_DATA}", texto)
        ),
        "data_pagamento": _data(_buscar(rf"DATA PAGAMENTO:\s*{_DATA}", texto)),
        "valor": bruto,
        "valor_descontos": total_descontos if descontos else None,
        "valor_liquido": liquido,
        "descontos": descontos or None,
    }


_LEITORES = {
    NOTA_EMPENHO: _ler_empenho,
    NFS_E: _ler_nfse,
    COMPROVANTE_PAGAMENTO: _ler_comprovante,
}


def ler_documento(setor: str, nome: str, texto: str) -> dict[str, Any] | None:
    """Campos do documento, ou None quando não é um dos três tipos.

    ``campos_ausentes`` lista o que era esperado e não foi encontrado.
    """
    tipo = classificar(setor, nome, texto)
    if tipo is None:
        return None
    campos = _LEITORES[tipo](_dobrar(texto), nome)
    campos["tipo_documento"] = tipo
    campos["campos_ausentes"] = [
        c for c in CAMPOS_ESSENCIAIS[tipo] if campos.get(c) is None
    ]
    return campos
