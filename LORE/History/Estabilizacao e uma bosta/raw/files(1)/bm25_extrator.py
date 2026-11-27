#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BM25 Extractor - extração proporcional de frases (verbatim) por arquivo.

Segue a especificação Bm25.md:
  FASE 0  contagem de caracteres (comando real: wc --bytes)
  FASE 1  N_FRASES[i] = min(total_sent, ceil(total_sent*MAX_RATIO),
                            max(MIN_FRASES, ceil(CHARS[i]/RATIO)))
  FASE 2  carregamento + segmentação em sentenças
  FASE 3  índice invertido por sentença
  FASE 4  extração BM25 arquivo por arquivo (sequencial, sem paralelismo)
  FASE 5  escrita de frases_arquivo_N.txt

O índice (index.md) só guia a busca: define assuntos e camadas (entidades).
Nenhuma frase é gerada; todas são copiadas verbatim das fontes.
"""

import hashlib
import os
import re
import subprocess
import sys
import unicodedata

# ----------------------------------------------------------------------------
# Parâmetros
# ----------------------------------------------------------------------------
DIRETORIO_ENTRADA = "/mnt/user-data/uploads"
DIRETORIO_SAIDA = "/mnt/user-data/outputs"
ARQUIVO_INDICE = os.path.join(DIRETORIO_ENTRADA, "index.md")
MODELO_FONTE = "Zumbi_part_{:02d}.txt"
QTD_ARQUIVOS = 10

RATIO = 100
MIN_FRASES = 50
MAX_RATIO = 0.20
K1 = 1.5
B = 0.75
TAMANHO_MINIMO_SENTENCA = 20

# ----------------------------------------------------------------------------
# PART B - primitivas matemáticas puras
# ----------------------------------------------------------------------------


def abs_puro(x):
    if x < 0:
        return -x
    return x


def min_puro(a, b):
    if a < b:
        return a
    return b


def max_puro(a, b):
    if a > b:
        return a
    return b


def clamp01(v):
    if v < 0:
        return 0.0
    if v > 1:
        return 1.0
    return v


def teto_puro(x):
    inteiro = int(x)
    if inteiro == x:
        return inteiro
    if x > 0:
        return inteiro + 1
    return inteiro


def sqrt_puro(x):
    if x <= 0:
        return 0.0
    estimativa = x if x >= 1 else 1.0
    for _ in range(60):
        estimativa = 0.5 * (estimativa + x / estimativa)
    return estimativa


def _serie_atanh(z):
    z2 = z * z
    termo = z
    soma = 0.0
    n = 1
    while abs_puro(termo / n) > 1e-18:
        soma += termo / n
        termo *= z2
        n += 2
    return soma


def ln2_constante():
    # ln 2 = 2 * atanh(1/3)
    return 2.0 * _serie_atanh(1.0 / 3.0)


LN2 = ln2_constante()


def ln_puro(x):
    # redução ao intervalo [1, 2) + série atanh
    k = 0
    while x >= 2.0:
        x /= 2.0
        k += 1
    while x < 1.0:
        x *= 2.0
        k -= 1
    z = (x - 1.0) / (x + 1.0)
    return k * LN2 + 2.0 * _serie_atanh(z) if z != 0 else k * LN2


# ----------------------------------------------------------------------------
# Tokenização
# ----------------------------------------------------------------------------
STOPWORDS = set("""
a o as os um uma uns umas de do da dos das em no na nos nas por para com sem sob sobre
e ou mas que se como mais menos muito muita muitos muitas ja nao sim eu tu ele ela nos
voce voces eles elas me te lhe lhes meu minha meus minhas seu sua seus suas isso isto
aquilo esse essa esses essas este esta estes estas aquele aquela ao aos pela pelo pelas
pelos ser estar ter foi era sao esta estao tem tinha vai vou ate entre quando onde tambem
the an and or but of to in on at by for with without from as is are was were be been being
this that these those it its he she they them his her their we you your i me my our
not no yes so if then than too very can could would should will just do does did done
have has had into out up down over under about after before again there here what which
who whom whose why how all any both each few more most other some such only own same
msg ref layer layers main subject subjects transition
""".split())


def normalizar(texto):
    decomposto = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def tokenizar(texto):
    return re.findall(r"[a-z0-9]+", normalizar(texto))


def tokens_de_consulta(texto):
    saida = []
    vistos = set()
    for t in tokenizar(texto):
        if len(t) < 3 or t.isdigit() or t in STOPWORDS:
            continue
        if t not in vistos:
            vistos.add(t)
            saida.append(t)
    return saida


# ----------------------------------------------------------------------------
# Estrutura de memória
# ----------------------------------------------------------------------------


class MemoriaExt:
    def __init__(self):
        self.INDICE = []
        self.FONTES = {}
        self.SENTENCAS = {}
        self.SENT_POR_ID = {}
        self.IDX = {}
        self.DF = {}
        self.SENT_LEN = {}
        self.AVGDL = 0.0
        self.N_SENTENCAS = 0
        self.CHARS = {}
        self.NOME_FONTE = {}
        self.N_FRASES = {}
        self.LOG_EXTRACAO = []
        self.ARQUIVOS_SAIDA = {}
        self.FRASES_EXTRAIDAS = {}
        self._cache_idf = {}
        self._cache_scores_entidade = {}
        self._cache_score_global = None


# ----------------------------------------------------------------------------
# PART A - leitura do índice
# ----------------------------------------------------------------------------


def ext_load_index(texto_indice):
    marco = texto_indice.find("### THE COMPLETE STRUCTURED MAP")
    corpo = texto_indice[marco:] if marco >= 0 else texto_indice
    fim = corpo.find("### [POST-MAP")
    if fim >= 0:
        corpo = corpo[:fim]

    entidades = []
    assunto_numero = None
    assunto_titulo = None
    for linha in corpo.splitlines():
        linha = linha.strip()
        m_assunto = re.match(r"^\*\*Main Subject (\d+):\s*(.+?)\*\*$", linha)
        if m_assunto:
            assunto_numero = m_assunto.group(1)
            assunto_titulo = m_assunto.group(2)
            continue
        m_layer = re.match(r"^\*\s+Layer (\d+\.\d+):\s*(.+)$", linha)
        if m_layer and assunto_titulo is not None:
            camada = m_layer.group(1)
            corpo_camada = re.sub(r"\s*[—-]\s*\[ref:[^\]]*\]\s*$", "", m_layer.group(2))
            titulo = "Layer " + camada + " - " + assunto_titulo
            termos = tokens_de_consulta(assunto_titulo + " " + corpo_camada)
            entidades.append({
                "entidade_id": hashlib.md5(titulo.encode("utf-8")).hexdigest()[:10],
                "titulo": titulo,
                "camada": camada,
                "termos_chave": termos,
                "livro_origem": "Assunto " + assunto_numero + ": " + assunto_titulo,
            })
    return entidades


# ----------------------------------------------------------------------------
# PART C - FASE 0 / FASE 1 / carregamento
# ----------------------------------------------------------------------------


def ext_contar_caracteres(caminhos_por_id):
    # FASE 0: comando real de contagem (wc --bytes) para todos os arquivos
    ids = list(caminhos_por_id.keys())
    comando = ["wc", "--bytes"] + [caminhos_por_id[i] for i in ids]
    resultado = subprocess.run(comando, capture_output=True, text=True, check=True)
    contagens = {}
    for linha in resultado.stdout.strip().splitlines():
        partes = linha.split()
        if len(partes) == 2 and partes[1] != "total":
            contagens[partes[1]] = int(partes[0])
    return {i: contagens[caminhos_por_id[i]] for i in ids}


def ext_calcular_proporcao(MEM, ratio, min_frases, max_ratio):
    for arquivo_id, n_chars in MEM.CHARS.items():
        total_sent = len(MEM.SENTENCAS[arquivo_id])
        bruto = teto_puro(n_chars / ratio)
        com_piso = max_puro(min_frases, bruto)
        com_teto_pct = min_puro(com_piso, teto_puro(total_sent * max_ratio))
        com_teto_total = min_puro(com_teto_pct, total_sent)
        MEM.N_FRASES[arquivo_id] = com_teto_total
    return MEM


def ext_segmentar_sentencas(texto, arquivo_id):
    sentencas = []
    indice = 0
    paragrafos = []
    pos = 0
    for m in re.finditer(r"\n[ \t\r]*\n", texto):
        paragrafos.append((pos, texto[pos:m.start()]))
        pos = m.end()
    paragrafos.append((pos, texto[pos:]))

    for numero_par, (inicio_par, paragrafo) in enumerate(paragrafos, start=1):
        cursor_local = 0
        for pedaco in re.split(r"(?<=[.!?…])\s+", paragrafo):
            sentenca = pedaco.strip()
            if len(sentenca) < TAMANHO_MINIMO_SENTENCA:
                continue
            deslocamento = paragrafo.find(sentenca, cursor_local)
            if deslocamento < 0:
                continue
            cursor_local = deslocamento + len(sentenca)
            indice += 1
            sentencas.append({
                "sent_id": arquivo_id + "_s" + format(indice, "05d"),
                "texto": sentenca,
                "offset": inicio_par + deslocamento,
                "paragrafo": numero_par,
            })
    return sentencas


def ext_load_file(MEM, arquivo_id, texto):
    MEM.FONTES[arquivo_id] = texto
    MEM.SENTENCAS[arquivo_id] = ext_segmentar_sentencas(texto, arquivo_id)
    for s in MEM.SENTENCAS[arquivo_id]:
        MEM.SENT_POR_ID[s["sent_id"]] = s
    return MEM


def ext_load_all(MEM, arquivos):
    for arquivo_id, texto in arquivos.items():
        MEM = ext_load_file(MEM, arquivo_id, texto)
    MEM.N_SENTENCAS = sum(len(v) for v in MEM.SENTENCAS.values())
    soma_len = 0
    for arquivo_id in MEM.SENTENCAS:
        for s in MEM.SENTENCAS[arquivo_id]:
            n = len(tokenizar(s["texto"]))
            MEM.SENT_LEN[(arquivo_id, s["sent_id"])] = n
            soma_len += n
    MEM.AVGDL = soma_len / MEM.N_SENTENCAS
    return MEM


# ----------------------------------------------------------------------------
# PART D - índice invertido por sentença
# ----------------------------------------------------------------------------


def ext_build_index(MEM):
    for arquivo_id in MEM.SENTENCAS:
        for s in MEM.SENTENCAS[arquivo_id]:
            tf_local = {}
            for t in tokenizar(s["texto"]):
                if t in STOPWORDS or len(t) < 3:
                    continue
                tf_local[t] = tf_local.get(t, 0) + 1
            for t, tf in tf_local.items():
                if t not in MEM.IDX:
                    MEM.IDX[t] = []
                MEM.IDX[t].append((arquivo_id, s["sent_id"], tf))
                MEM.DF[t] = MEM.DF.get(t, 0) + 1
    return MEM


# ----------------------------------------------------------------------------
# PART E - BM25 por sentença
# ----------------------------------------------------------------------------


def ext_idf(MEM, termo):
    if termo in MEM._cache_idf:
        return MEM._cache_idf[termo]
    n_q = MEM.DF.get(termo, 0)
    N = MEM.N_SENTENCAS
    valor = ln_puro(1.0 + (N - n_q + 0.5) / (n_q + 0.5))
    MEM._cache_idf[termo] = valor
    return valor


def ext_bm25_term(MEM, termo, arquivo_id, sent_id, tf, k1, b):
    dl = MEM.SENT_LEN[(arquivo_id, sent_id)]
    denom = tf + k1 * (1.0 - b + b * dl / MEM.AVGDL)
    numer = tf * (k1 + 1.0)
    return ext_idf(MEM, termo) * (numer / denom)


def ext_bm25_query(MEM, query_terms, k1, b):
    scores = {}
    for termo in query_terms:
        if termo not in MEM.IDX:
            continue
        for arquivo_id, sent_id, tf in MEM.IDX[termo]:
            s = ext_bm25_term(MEM, termo, arquivo_id, sent_id, tf, k1, b)
            chave = (arquivo_id, sent_id)
            scores[chave] = scores.get(chave, 0.0) + s
    return scores


def ext_top_k(scores, k, arquivo_id):
    pares = [(chave, s) for chave, s in scores.items() if chave[0] == arquivo_id]
    pares.sort(key=lambda p: (-p[1], p[0][1]))
    return pares[0:min_puro(k, len(pares))]


# ----------------------------------------------------------------------------
# PART F - extração por arquivo
# ----------------------------------------------------------------------------


def scores_da_entidade(MEM, entidade, k1, b):
    chave = entidade["entidade_id"]
    if chave not in MEM._cache_scores_entidade:
        MEM._cache_scores_entidade[chave] = ext_bm25_query(MEM, entidade["termos_chave"], k1, b)
    return MEM._cache_scores_entidade[chave]


def score_global(MEM, entidades, k1, b):
    if MEM._cache_score_global is None:
        total = {}
        for ent in entidades:
            for chave, s in scores_da_entidade(MEM, ent, k1, b).items():
                total[chave] = total.get(chave, 0.0) + s
        MEM._cache_score_global = total
    return MEM._cache_score_global


def ext_extrair_frases_arquivo(MEM, arquivo_id, entidades, k1, b):
    n_alvo = MEM.N_FRASES[arquivo_id]
    frases = []
    vistos = set()
    n_por_entidade = max_puro(1, teto_puro(n_alvo / len(entidades)))

    for ent in entidades:
        scores = scores_da_entidade(MEM, ent, k1, b)
        for (arq, sent_id), score in ext_top_k(scores, n_por_entidade, arquivo_id):
            if sent_id in vistos:
                continue
            vistos.add(sent_id)
            s = MEM.SENT_POR_ID[sent_id]
            frases.append({
                "sent_id": sent_id, "texto": s["texto"], "offset": s["offset"],
                "paragrafo": s["paragrafo"], "entidade_id": ent["entidade_id"],
                "camada": ent["camada"], "livro_origem": ent["livro_origem"],
                "score": score,
            })
            if len(frases) >= n_alvo:
                break
        if len(frases) >= n_alvo:
            break

    # Preenchimento: ordena as sentenças restantes pelo score global (BM25 somado
    # de todas as entidades); empates (inclusive score 0) em ordem de documento.
    if len(frases) < n_alvo:
        global_scores = score_global(MEM, entidades, k1, b)
        restantes = [s for s in MEM.SENTENCAS[arquivo_id] if s["sent_id"] not in vistos]
        restantes.sort(key=lambda s: (-global_scores.get((arquivo_id, s["sent_id"]), 0.0), s["sent_id"]))
        for s in restantes:
            frases.append({
                "sent_id": s["sent_id"], "texto": s["texto"], "offset": s["offset"],
                "paragrafo": s["paragrafo"], "entidade_id": None, "camada": "-",
                "livro_origem": "preenchimento (score global)",
                "score": global_scores.get((arquivo_id, s["sent_id"]), 0.0),
            })
            vistos.add(s["sent_id"])
            if len(frases) >= n_alvo:
                break

    frases = frases[0:n_alvo]
    MEM.LOG_EXTRACAO.append({
        "arquivo_id": arquivo_id, "n_alvo": n_alvo, "n_extraidas": len(frases),
        "sent_ids": [f["sent_id"] for f in frases],
    })
    return frases


def ext_gerar_arquivo_saida(MEM, arquivo_id, frases):
    numero = arquivo_id.split("_")[1]
    nome = "frases_" + arquivo_id + ".txt"
    caminho = os.path.join(DIRETORIO_SAIDA, nome)
    blocos = []
    for f in frases:
        cabecalho = ("[ref: " + f["sent_id"] + " | fonte: " + MEM.NOME_FONTE[arquivo_id]
                     + " | offset: " + str(f["offset"]) + " | par: " + str(f["paragrafo"])
                     + " | camada: " + f["camada"] + " | score: " + format(f["score"], ".4f") + "]")
        blocos.append(cabecalho + "\n" + f["texto"] + "\n")
    conteudo = "\n".join(blocos)
    with open(caminho, "w", encoding="utf-8") as saida:
        saida.write(conteudo)
    MEM.ARQUIVOS_SAIDA[arquivo_id] = {"nome": nome, "n_frases": len(frases), "numero": numero}
    return MEM


# ----------------------------------------------------------------------------
# PART G - execução
# ----------------------------------------------------------------------------


def ext_run():
    os.makedirs(DIRETORIO_SAIDA, exist_ok=True)
    MEM = MemoriaExt()

    with open(ARQUIVO_INDICE, "r", encoding="utf-8", errors="replace") as f:
        MEM.INDICE = ext_load_index(f.read())

    caminhos = {}
    for n in range(1, QTD_ARQUIVOS + 1):
        arquivo_id = "arquivo_" + str(n)
        caminhos[arquivo_id] = os.path.join(DIRETORIO_ENTRADA, MODELO_FONTE.format(n))
        MEM.NOME_FONTE[arquivo_id] = MODELO_FONTE.format(n)

    # FASE 0
    MEM.CHARS = ext_contar_caracteres(caminhos)
    print("CHARS medidos (wc --bytes):", MEM.CHARS)

    # FASE 2 (precisa vir antes do teto por sentenças da FASE 1)
    arquivos = {}
    for arquivo_id, caminho in caminhos.items():
        with open(caminho, "r", encoding="utf-8", errors="replace") as f:
            arquivos[arquivo_id] = f.read()
    MEM = ext_load_all(MEM, arquivos)

    # FASE 1
    MEM = ext_calcular_proporcao(MEM, RATIO, MIN_FRASES, MAX_RATIO)
    print("N_FRASES calculado:", MEM.N_FRASES)

    # FASE 3
    MEM = ext_build_index(MEM)

    # FASE 4 (sequencial)
    for arquivo_id in MEM.FONTES:
        print("[" + arquivo_id + "] extraindo " + str(MEM.N_FRASES[arquivo_id]) + " frases...")
        frases = ext_extrair_frases_arquivo(MEM, arquivo_id, MEM.INDICE, K1, B)
        # verificação de verbatim: o texto deve existir exatamente no offset da fonte
        for fr in frases:
            trecho = MEM.FONTES[arquivo_id][fr["offset"]:fr["offset"] + len(fr["texto"])]
            assert trecho == fr["texto"], "frase não verbatim: " + fr["sent_id"]
        MEM.FRASES_EXTRAIDAS[arquivo_id] = frases
        print("[" + arquivo_id + "] " + str(len(frases)) + " frases extraídas (verbatim verificado).")

    # FASE 5
    for arquivo_id, frases in MEM.FRASES_EXTRAIDAS.items():
        MEM = ext_gerar_arquivo_saida(MEM, arquivo_id, frases)
    return MEM


def montar_relatorio(MEM):
    linhas = []
    linhas.append("===== RELATÓRIO DE EXTRAÇÃO PROPORCIONAL =====")
    linhas.append("Parâmetros:")
    linhas.append("  RATIO            = %d (1 frase / %d chars)" % (RATIO, RATIO))
    linhas.append("  MIN_FRASES       = %d" % MIN_FRASES)
    linhas.append("  MAX_RATIO        = %.2f (teto de %d%% das sentenças)" % (MAX_RATIO, int(MAX_RATIO * 100)))
    linhas.append("  k1               = %s" % K1)
    linhas.append("  b                = %s" % B)
    linhas.append("")
    linhas.append("Inventário (FASE 0 / FASE 1):")
    for n in range(1, QTD_ARQUIVOS + 1):
        a = "arquivo_" + str(n)
        linhas.append("  %-14s (%s) -> CHARS = %d, sentenças = %d, N_FRASES_ALVO = %d" % (
            a + ".txt", MEM.NOME_FONTE[a], MEM.CHARS[a], len(MEM.SENTENCAS[a]), MEM.N_FRASES[a]))
    linhas.append("")
    linhas.append("Resultado (FASE 4):")
    total = 0
    for n in range(1, QTD_ARQUIVOS + 1):
        a = "arquivo_" + str(n)
        qtd = len(MEM.FRASES_EXTRAIDAS[a])
        total += qtd
        linhas.append("  %-14s -> N_frases_extraidas = %d" % (a + ".txt", qtd))
    linhas.append("")
    linhas.append("Total:")
    linhas.append("  N_arquivos_lidos       = %d" % len(MEM.FONTES))
    linhas.append("  N_sentencas_indexadas  = %d" % MEM.N_SENTENCAS)
    linhas.append("  N_entidades_no_indice  = %d" % len(MEM.INDICE))
    linhas.append("  avgdl                  = %.4f" % MEM.AVGDL)
    linhas.append("  N_total_frases         = %d" % total)
    linhas.append("")
    linhas.append("Livro/assunto de origem das frases extraídas (por arquivo):")
    for n in range(1, QTD_ARQUIVOS + 1):
        a = "arquivo_" + str(n)
        contagem = {}
        for fr in MEM.FRASES_EXTRAIDAS[a]:
            contagem[fr["livro_origem"]] = contagem.get(fr["livro_origem"], 0) + 1
        linhas.append("  " + a + ".txt:")
        for livro in sorted(contagem):
            linhas.append("      %-70s %d" % (livro, contagem[livro]))
    linhas.append("")
    linhas.append("Saída:")
    for n in range(1, QTD_ARQUIVOS + 1):
        linhas.append("  frases_arquivo_%d.txt  ✓" % n)
    linhas.append("")
    linhas.append("Regras cumpridas:")
    linhas.append("  - Frases copiadas verbatim (nunca geradas): SIM (assert texto == fonte[offset])")
    linhas.append("  - Nenhuma tabela criada: SIM")
    linhas.append("  - Nenhuma frase de ativação gerada: SIM")
    linhas.append("  - Execução recursiva nos 10 arquivos (sequencial): SIM")
    linhas.append("  - N_frases dinâmico por arquivo (não top_k fixo): SIM")
    linhas.append("  - Comando de contagem de caracteres executado primeiro: SIM (wc --bytes)")
    return "\n".join(linhas)


if __name__ == "__main__":
    memoria = ext_run()
    relatorio = montar_relatorio(memoria)
    print()
    print(relatorio)
    with open(os.path.join(DIRETORIO_SAIDA, "relatorio_extracao.txt"), "w", encoding="utf-8") as saida:
        saida.write(relatorio + "\n")
