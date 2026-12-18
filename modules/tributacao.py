"""
PRIORIDADE 1 — Tributação (NCM / origem / dados de IPI)

Busca os produtos no Tiny, compara os campos fiscais com as regras e:

  - levantamento (--levantamento): SÓ LÊ e grava uma planilha com o que
    está hoje no Tiny (SKU, categoria, NCM, origem) e a regra que valeria
    para cada produto. Não altera nada.
  - simulação (padrão): só REPORTA as divergências encontradas
  - aplicar (--aplicar): CORRIGE via API as divergências

ONDE FICAM AS REGRAS
  - config/regras_tributacao.json: política (o que pode ser corrigido e
    como), regra padrão, regras por categoria e SKUs ignorados.
  - config/regras_tributacao_sku.csv: uma linha por SKU, com NCM e origem
    tirados da nota de compra. É a fonte principal.
  Prioridade: SKU > categoria > padrão.

O que a API v3 deixa gravar no produto (documentação oficial):
  - ncm e origem (raiz do produto; origem é texto "0" a "8")
  - dentro de "tributacao": classeIPI, valorIPIFixo, gtinEmbalagem
CST de ICMS/PIS/COFINS NÃO fica no produto: o Tiny calcula na nota.

A listagem (GET /produtos) não traz esses detalhes, por isso cada produto
é lido por inteiro (GET /produtos/{id}). Isso consome cota da API.
"""
import csv
import json
import re
from datetime import datetime
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
REGRAS_PATH = CONFIG_DIR / "regras_tributacao.json"
REGRAS_SKU_PATH = CONFIG_DIR / "regras_tributacao_sku.csv"

CAMPOS_RAIZ = ("ncm", "origem", "gtin", "unidade")
CAMPOS_TRIBUTACAO = ("classeIPI", "valorIPIFixo", "gtinEmbalagem")
CAMPOS_SUPORTADOS = CAMPOS_RAIZ + CAMPOS_TRIBUTACAO
COLUNAS_INFO_CSV = ("sku", "fonte", "conferido_em", "observacao")
MODOS_VALIDOS = ("corrigir_divergente", "so_preencher_vazio")


class RegrasInvalidas(ValueError):
    pass


# --------------------------------------------------------------------------
# Normalização e validação
# --------------------------------------------------------------------------

def _so_digitos(valor) -> str:
    return re.sub(r"\D", "", str(valor or ""))


def _normalizar(campo: str, valor) -> str:
    """Forma usada só para COMPARAR (ex.: '8517.62.31' == '85176231')."""
    if valor is None:
        return ""
    if campo == "ncm":
        return _so_digitos(valor)
    if campo == "origem":
        texto = str(valor).strip()
        return str(int(texto)) if texto.isdigit() else texto
    return str(valor).strip()


def _validar_regra(regra: dict, onde: str) -> list:
    erros = []
    for campo, valor in regra.items():
        if campo not in CAMPOS_SUPORTADOS:
            erros.append(f"{onde}: campo '{campo}' não é suportado (use {', '.join(CAMPOS_SUPORTADOS)})")
            continue
        if campo == "ncm" and not re.fullmatch(r"\d{8}", _so_digitos(valor)):
            erros.append(f"{onde}: NCM '{valor}' precisa ter 8 dígitos")
        if campo == "origem" and not re.fullmatch(r"[0-8]", str(valor).strip()):
            erros.append(f"{onde}: origem '{valor}' precisa ser um número de 0 a 8")
    return erros


# --------------------------------------------------------------------------
# Carregamento das regras
# --------------------------------------------------------------------------

def _ler_csv_sku(caminho: Path) -> dict:
    if not caminho.exists():
        return {}
    texto = caminho.read_text(encoding="utf-8-sig")
    linhas = [l for l in texto.splitlines() if l.strip() and not l.lstrip().startswith("#")]
    leitor = csv.DictReader(linhas, delimiter=";")
    regras = {}
    for numero, linha in enumerate(leitor, start=2):
        sku = (linha.get("sku") or "").strip()
        if not sku:
            continue
        if sku in regras:
            raise RegrasInvalidas(f"{caminho.name}: SKU '{sku}' aparece mais de uma vez")
        regra = {}
        for coluna, valor in linha.items():
            if coluna is None or coluna in COLUNAS_INFO_CSV:
                continue
            valor = (valor or "").strip()
            if valor:
                regra[coluna.strip()] = _so_digitos(valor) if coluna.strip() == "ncm" else valor
        if regra:
            regras[sku] = regra
    return regras


def carregar_regras(regras_path: Path = REGRAS_PATH, regras_sku_path: Path = REGRAS_SKU_PATH) -> dict:
    regras = json.loads(regras_path.read_text(encoding="utf-8"))
    regras.setdefault("politica", {})
    regras["politica"].setdefault("modo", "corrigir_divergente")
    regras["politica"].setdefault("campos", ["ncm", "origem"])
    regras.setdefault("regra_padrao", {})
    regras.setdefault("por_categoria", {})
    regras.setdefault("ignorar_skus", [])

    por_sku = dict(regras.get("por_sku", {}))  # aceita o formato antigo também
    por_sku.update(_ler_csv_sku(regras_sku_path))
    regras["por_sku"] = por_sku

    erros = []
    if regras["politica"]["modo"] not in MODOS_VALIDOS:
        erros.append(f"politica.modo deve ser um de {MODOS_VALIDOS}")
    for campo in regras["politica"]["campos"]:
        if campo not in CAMPOS_SUPORTADOS:
            erros.append(f"politica.campos: '{campo}' não é suportado")
    erros += _validar_regra(regras["regra_padrao"], "regra_padrao")
    for nome, regra in regras["por_categoria"].items():
        erros += _validar_regra(regra, f"categoria '{nome}'")
    for sku, regra in regras["por_sku"].items():
        erros += _validar_regra(regra, f"SKU '{sku}'")
    if erros:
        raise RegrasInvalidas("Regras de tributação inválidas:\n  - " + "\n  - ".join(erros))
    return regras


def tem_regras(regras: dict) -> bool:
    return bool(regras["regra_padrao"] or regras["por_categoria"] or regras["por_sku"])


# --------------------------------------------------------------------------
# Aplicação das regras a um produto
# --------------------------------------------------------------------------

def _categoria_do_produto(produto: dict) -> tuple:
    """Devolve (caminho completo, nome) da categoria, quando existirem."""
    categoria = produto.get("categoria") or {}
    return (categoria.get("caminhoCompleto") or "").strip(), (categoria.get("nome") or "").strip()


def _regra_para_produto(produto: dict, regras: dict) -> tuple:
    """Devolve (regra, origem_da_regra)."""
    sku = (produto.get("sku") or "").strip()
    caminho, nome = _categoria_do_produto(produto)

    regra = dict(regras.get("regra_padrao", {}))
    fonte = "padrao" if regra else ""

    por_categoria = regras.get("por_categoria", {})
    chave_categoria = caminho if caminho in por_categoria else nome if nome in por_categoria else None
    if chave_categoria:
        regra.update(por_categoria[chave_categoria])
        fonte = f"categoria:{chave_categoria}"

    if sku and sku in regras.get("por_sku", {}):
        regra.update(regras["por_sku"][sku])
        fonte = "sku"

    campos_permitidos = set(regras["politica"]["campos"])
    regra = {c: v for c, v in regra.items() if c in campos_permitidos}
    return regra, fonte


def _valor_atual(produto: dict, campo: str):
    if campo in CAMPOS_RAIZ:
        return produto.get(campo)
    return (produto.get("tributacao") or {}).get(campo)


def _campos_divergentes(produto: dict, regra: dict, modo: str) -> dict:
    divergencias = {}
    for campo, valor_esperado in regra.items():
        valor_atual = _valor_atual(produto, campo)
        if _normalizar(campo, valor_atual) == _normalizar(campo, valor_esperado):
            continue
        if modo == "so_preencher_vazio" and _normalizar(campo, valor_atual) != "":
            continue
        divergencias[campo] = (valor_atual, valor_esperado)
    return divergencias


def _montar_payload(produto: dict, divergencias: dict) -> dict:
    payload = {"sku": produto.get("sku"), "descricao": produto.get("descricao")}
    tributacao_payload = {}
    for campo, (_atual, esperado) in divergencias.items():
        if campo in CAMPOS_RAIZ:
            payload[campo] = esperado
        else:
            tributacao_payload[campo] = esperado
    if tributacao_payload:
        payload["tributacao"] = tributacao_payload
    return payload


# --------------------------------------------------------------------------
# Rotinas chamadas pelo main.py
# --------------------------------------------------------------------------

def diagnosticar_um_produto(client) -> dict:
    pagina = client.get("/produtos", params={"limit": 1, "offset": 0})
    itens = pagina.get("itens", [])
    if not itens:
        return {}
    return client.get(f"/produtos/{itens[0]['id']}")


def _carregar_origem_notas(caminho) -> dict:
    """Lê o origem_custo_auto.csv (exportação do Drive), se informado.
    Devolve {sku: 'I' ou 'N'} com a origem estimada pela nota de compra."""
    if not caminho:
        return {}
    caminho = Path(caminho)
    with caminho.open(encoding="utf-8-sig") as arquivo:
        return {
            (linha.get("sku") or "").strip(): (linha.get("origem") or "").strip()
            for linha in csv.DictReader(arquivo, delimiter=";")
            if (linha.get("sku") or "").strip()
        }


def levantamento(client, pasta_saida: Path, origem_notas_csv=None) -> Path:
    """Só leitura: grava uma planilha com a situação fiscal atual de cada produto."""
    regras = carregar_regras()
    origem_notas = _carregar_origem_notas(origem_notas_csv)
    resumos = client.listar_todas_paginas("/produtos")

    caminho = pasta_saida / f"levantamento_tributacao_{datetime.now():%Y-%m-%d_%H%M%S}.csv"
    colunas = [
        "id", "sku", "descricao", "situacao", "tipo", "categoria",
        "ncm_atual", "origem_atual", "regra_fonte", "ncm_regra", "origem_regra",
        "origem_pela_nota", "origem_sugerida", "divergencias",
    ]
    with caminho.open("w", encoding="utf-8-sig", newline="") as arquivo:
        escritor = csv.DictWriter(arquivo, fieldnames=colunas, delimiter=";")
        escritor.writeheader()
        for resumo in resumos:
            produto = client.get(f"/produtos/{resumo['id']}")
            caminho_cat, nome_cat = _categoria_do_produto(produto)
            regra, fonte = _regra_para_produto(produto, regras)
            divergencias = _campos_divergentes(produto, regra, regras["politica"]["modo"])
            sku = (produto.get("sku") or "").strip()
            pela_nota = origem_notas.get(sku, "")
            sugerida = "2" if pela_nota == "I" else ("0" if pela_nota == "N" else "")
            escritor.writerow({
                "id": produto.get("id"),
                "sku": sku,
                "descricao": produto.get("descricao"),
                "situacao": produto.get("situacao"),
                "tipo": produto.get("tipo"),
                "categoria": caminho_cat or nome_cat,
                "ncm_atual": produto.get("ncm"),
                "origem_atual": produto.get("origem"),
                "regra_fonte": fonte,
                "ncm_regra": regra.get("ncm", ""),
                "origem_regra": regra.get("origem", ""),
                "origem_pela_nota": {"I": "importado", "N": "nacional"}.get(pela_nota, ""),
                "origem_sugerida": sugerida,
                "divergencias": ", ".join(
                    f"{c}: {a!r} -> {e!r}" for c, (a, e) in divergencias.items()
                ),
            })
    return caminho


def rodar(client, aplicar: bool = False) -> list:
    regras = carregar_regras()
    if not tem_regras(regras):
        print("[tributacao] nenhuma regra preenchida (JSON e planilha por SKU vazios): nada a fazer.")
        return []

    ignorar = set(regras["ignorar_skus"])
    modo = regras["politica"]["modo"]
    resumos = client.listar_todas_paginas("/produtos")
    relatorio = []

    for resumo in resumos:
        if (resumo.get("sku") or "").strip() in ignorar:
            continue
        produto = client.get(f"/produtos/{resumo['id']}")
        regra, fonte = _regra_para_produto(produto, regras)
        divergencias = _campos_divergentes(produto, regra, modo)
        if not divergencias:
            continue

        item = {
            "id": produto.get("id"),
            "sku": produto.get("sku"),
            "descricao": produto.get("descricao"),
            "regra_fonte": fonte,
            "divergencias": divergencias,
            "corrigido": False,
        }

        if aplicar:
            client.put(f"/produtos/{produto['id']}", json_body=_montar_payload(produto, divergencias))
            item["corrigido"] = True

        relatorio.append(item)

    return relatorio
