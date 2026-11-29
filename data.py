"""Camada de dados do TechTrack.

Todas as operações com o banco SQLite ficam neste arquivo.
A interface e o main.py chamam as funções daqui.
"""

import csv
import io
import re
import sqlite3
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).with_name("techtrack.db")

TIPOS_MOVIMENTACAO = ["Entrega", "Transferência", "Devolução"]
SETOR_TI = "TI"

SETORES_PADRAO = [
    "ADM", "Logística", "Curadoria", "Qualidade", "Ceti", SETOR_TI
]

TIPOS_MAQUINA_PADRAO = [
    "CPU", "Notebook", "Minidesk", "Desktop",
    "Workstation", "All-in-one", "Servidor", "Outro"
]

OPCOES_TIPOS = (
    "setor", "modelo", "fabricante", "tipo_equipamento"
)

# Motivos das movimentações de estoque
MOTIVOS_SAIDA = ["Troca", "Acréscimo"]
MOTIVOS_ENTRADA = ["Devolução", "Excedente no setor"]

# Periféricos com esta quantidade ou menos entram em "Atenção" (0 = "Esgotado")
LIMITE_ESTOQUE_BAIXO = 10

# Importação em massa de máquinas por planilha
LIMITE_LINHAS_IMPORTACAO = 5000

# Nomes aceitos para cada coluna da planilha (comparados sem acento,
# sem espaços e sem diferença entre maiúsculas e minúsculas)
COLUNAS_PLANILHA = {
    "serial_number": {"serial", "serialnumber", "numeroserie",
                      "numerodeserie", "sn", "nserie"},
    "hostname": {"hostname", "host", "nomedamaquina", "nomedohost"},
    "tipo_equipamento": {"tipo", "tipodemaquina", "tipoequipamento",
                         "tipodeequipamento"},
    "modelo": {"modelo"},
    "fabricante": {"fabricante", "marca"},
    "colaborador": {"colaborador", "usuario", "responsavel"},
    "setor": {"setor", "departamento"},
}

OBRIGATORIAS_PLANILHA = {
    "serial_number": "Serial Number",
    "tipo_equipamento": "Tipo de máquina",
    "modelo": "Modelo",
    "fabricante": "Fabricante",
    "setor": "Setor",
}


# ---------- Conexão e funções auxiliares ----------

def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _limpar(valor):
    valor = str(valor or "").strip()
    return valor or None


def _para_dict(row):
    return {
        chave: ("" if row[chave] is None else row[chave])
        for chave in row.keys()
    }


def _quantidade_valida(valor):
    try:
        quantidade = int(valor)
    except (TypeError, ValueError):
        raise ValueError("Informe uma quantidade válida.")

    if quantidade <= 0:
        raise ValueError("A quantidade deve ser maior que zero.")

    return quantidade


def _buscar_item(c, item):
    """Localiza um periférico pelo ID ou pelo nome."""
    try:
        item_id = int(item)
        resultado = c.execute(
            "SELECT * FROM estoque_itens WHERE id = ?", (item_id,)
        ).fetchone()
        if resultado:
            return resultado
    except (TypeError, ValueError):
        pass

    nome = _limpar(item)
    if not nome:
        raise ValueError("Informe o periférico.")

    resultado = c.execute(
        "SELECT * FROM estoque_itens WHERE nome = ? COLLATE NOCASE",
        (nome,)
    ).fetchone()

    if not resultado:
        raise ValueError("Periférico não encontrado no estoque.")

    return resultado


# ---------- Inicialização do banco ----------

def init_db():
    """Cria as tabelas e atualiza bancos de versões anteriores."""

    with _conn() as c:

        c.execute("""
            CREATE TABLE IF NOT EXISTS equipamentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                serial_number TEXT NOT NULL UNIQUE,
                hostname TEXT UNIQUE,
                colaborador TEXT,
                setor TEXT,
                modelo TEXT,
                fabricante TEXT,
                tipo_equipamento TEXT DEFAULT 'CPU'
            )
        """)

        c.execute("""
            CREATE TABLE IF NOT EXISTS movimentacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                equipamento_id INTEGER NOT NULL,
                tipo TEXT NOT NULL,
                responsavel_operacao TEXT NOT NULL,
                data TEXT NOT NULL,
                colaborador_anterior TEXT,
                setor_anterior TEXT,
                colaborador_novo TEXT,
                setor_novo TEXT,
                motivo TEXT,
                FOREIGN KEY (equipamento_id) REFERENCES equipamentos(id)
            )
        """)

        # Opções de cadastro
        c.execute("""
            CREATE TABLE IF NOT EXISTS opcoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT NOT NULL,
                nome TEXT NOT NULL COLLATE NOCASE,
                UNIQUE (tipo, nome)
            )
        """)

        # Estoque de periféricos
        c.execute("""
            CREATE TABLE IF NOT EXISTS estoque_itens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                nome TEXT NOT NULL COLLATE NOCASE UNIQUE,
                quantidade INTEGER NOT NULL DEFAULT 0,
                data_atualizacao TEXT
            )
        """)

        # Histórico de movimentações do estoque
        c.execute("""
            CREATE TABLE IF NOT EXISTS estoque_movimentacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                tipo TEXT NOT NULL,
                quantidade INTEGER NOT NULL,
                destino TEXT,
                observacao TEXT,
                responsavel TEXT,
                data TEXT NOT NULL,
                motivo TEXT,
                FOREIGN KEY (item_id) REFERENCES estoque_itens(id)
            )
        """)

        # Atualização de bancos antigos
        existentes = {
            r["name"]
            for r in c.execute("PRAGMA table_info(equipamentos)")
        }

        novas = {
            "modelo": "TEXT",
            "fabricante": "TEXT",
            "tipo_equipamento": "TEXT DEFAULT 'CPU'"
        }

        for coluna, tipo in novas.items():
            if coluna not in existentes:
                c.execute(
                    f"ALTER TABLE equipamentos ADD COLUMN {coluna} {tipo}"
                )

        # Coluna "motivo" nas movimentações de estoque (bancos antigos)
        colunas_estoque = {
            r["name"]
            for r in c.execute("PRAGMA table_info(estoque_movimentacoes)")
        }

        if "motivo" not in colunas_estoque:
            c.execute(
                "ALTER TABLE estoque_movimentacoes ADD COLUMN motivo TEXT"
            )

        # Setores padrão
        if c.execute(
            "SELECT COUNT(*) FROM opcoes WHERE tipo='setor'"
        ).fetchone()[0] == 0:
            for nome in SETORES_PADRAO:
                c.execute(
                    "INSERT OR IGNORE INTO opcoes (tipo, nome) VALUES (?, ?)",
                    ("setor", nome)
                )

        # Tipos de máquina padrão
        if c.execute(
            "SELECT COUNT(*) FROM opcoes WHERE tipo='tipo_equipamento'"
        ).fetchone()[0] == 0:
            for nome in TIPOS_MAQUINA_PADRAO:
                c.execute(
                    "INSERT OR IGNORE INTO opcoes (tipo, nome) VALUES (?, ?)",
                    ("tipo_equipamento", nome)
                )

        # Adiciona às opções os valores já usados nas máquinas
        for tipo in OPCOES_TIPOS:
            c.execute(
                f"""
                INSERT OR IGNORE INTO opcoes (tipo, nome)
                SELECT DISTINCT ?, TRIM({tipo})
                FROM equipamentos
                WHERE {tipo} IS NOT NULL AND TRIM({tipo}) != ''
                """,
                (tipo,)
            )


# ---------- CRUD de equipamentos ----------

def listar(busca="", filtro="todos"):
    termo = f"%{(busca or '').strip()}%"

    sql = """
        SELECT * FROM equipamentos
        WHERE (
            serial_number LIKE ?
            OR hostname LIKE ?
            OR modelo LIKE ?
            OR fabricante LIKE ?
            OR colaborador LIKE ?
            OR setor LIKE ?
            OR tipo_equipamento LIKE ?
        )
    """

    params = [termo] * 7

    # Só o setor de TI tem máquinas disponíveis; nos demais, a máquina está em uso
    if filtro == "em_uso":
        sql += """
            AND ((colaborador IS NOT NULL AND colaborador != '')
                 OR LOWER(TRIM(COALESCE(setor, ''))) != LOWER(?))
        """
        params.append(SETOR_TI)
    elif filtro == "disponiveis":
        sql += """
            AND (colaborador IS NULL OR colaborador = '')
            AND LOWER(TRIM(COALESCE(setor, ''))) = LOWER(?)
        """
        params.append(SETOR_TI)

    sql += " ORDER BY id DESC"

    with _conn() as c:
        rows = c.execute(sql, params).fetchall()

    return [_para_dict(r) for r in rows]


def _validar(serial_number, modelo, fabricante, tipo_equipamento):
    serial = _limpar(serial_number)

    if not serial:
        raise ValueError("O Serial Number é obrigatório.")

    if not _limpar(modelo):
        raise ValueError("O Modelo é obrigatório.")

    if not _limpar(fabricante):
        raise ValueError("O Fabricante é obrigatório.")

    if not _limpar(tipo_equipamento):
        raise ValueError("O Tipo de máquina é obrigatório.")

    return serial


def criar(serial_number, hostname, colaborador, setor,
          modelo, fabricante, tipo_equipamento):

    serial = _validar(
        serial_number, modelo, fabricante, tipo_equipamento
    )

    if not _limpar(setor):
        raise ValueError("Selecione o setor.")

    try:
        with _conn() as c:
            c.execute("""
                INSERT INTO equipamentos
                (serial_number, hostname, colaborador, setor,
                 modelo, fabricante, tipo_equipamento)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                serial,
                _limpar(hostname),
                _limpar(colaborador),
                _limpar(setor),
                _limpar(modelo),
                _limpar(fabricante),
                _limpar(tipo_equipamento)
            ))

    except sqlite3.IntegrityError:
        raise ValueError(
            "Já existe um equipamento com esse Serial Number ou HostName."
        )


def atualizar(equip_id, serial_number, hostname, colaborador,
              setor, modelo, fabricante, tipo_equipamento):

    serial = _validar(
        serial_number, modelo, fabricante, tipo_equipamento
    )

    try:
        with _conn() as c:
            c.execute("""
                UPDATE equipamentos
                SET serial_number=?, hostname=?, colaborador=?,
                    setor=?, modelo=?, fabricante=?, tipo_equipamento=?
                WHERE id=?
            """, (
                serial,
                _limpar(hostname),
                _limpar(colaborador),
                _limpar(setor),
                _limpar(modelo),
                _limpar(fabricante),
                _limpar(tipo_equipamento),
                equip_id
            ))

    except sqlite3.IntegrityError:
        raise ValueError(
            "Já existe um equipamento com esse Serial Number ou HostName."
        )


def excluir(equip_id):
    with _conn() as c:
        c.execute(
            "DELETE FROM movimentacoes WHERE equipamento_id=?",
            (equip_id,)
        )
        c.execute(
            "DELETE FROM equipamentos WHERE id=?",
            (equip_id,)
        )


# ---------- Importação em massa (planilha) ----------

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
ERRO_ARQUIVO = "Arquivo inválido. Envie uma planilha .xlsx ou .csv."


def _chave_coluna(texto):
    """Normaliza o título de uma coluna: sem acento, sem símbolos, minúsculo."""
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    texto = "".join(ch for ch in texto if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]", "", texto.lower())


def _indice_coluna(referencia):
    """'A1' -> 0, 'B7' -> 1, 'AA3' -> 26. Devolve None se não achar."""
    achado = re.match(r"[A-Za-z]+", referencia or "")
    if not achado:
        return None

    indice = 0
    for letra in achado.group(0).upper():
        indice = indice * 26 + (ord(letra) - 64)

    return indice - 1


def _numero_para_texto(texto):
    """Célula numérica do Excel (ex.: 12345.0) vira texto sem o '.0'."""
    try:
        numero = float(texto)
    except ValueError:
        return texto

    if numero.is_integer() and abs(numero) < 1e15:
        return str(int(numero))

    return texto


def _ler_xlsx(conteudo):
    """Lê a primeira aba de um .xlsx usando só a biblioteca padrão."""
    try:
        arquivo = zipfile.ZipFile(io.BytesIO(conteudo))
    except zipfile.BadZipFile:
        raise ValueError(ERRO_ARQUIVO)

    with arquivo:
        nomes = set(arquivo.namelist())

        if "xl/workbook.xml" not in nomes:
            raise ValueError(ERRO_ARQUIVO)

        # Descobre qual arquivo guarda a primeira aba
        caminho_aba = "xl/worksheets/sheet1.xml"
        try:
            pasta = ET.fromstring(arquivo.read("xl/workbook.xml"))
            primeira = pasta.find(f"{NS}sheets/{NS}sheet")
            rid = primeira.get(f"{{{NS_REL}}}id")
            relacoes = ET.fromstring(
                arquivo.read("xl/_rels/workbook.xml.rels")
            )
            for rel in relacoes:
                if rel.get("Id") == rid:
                    alvo = (rel.get("Target") or "").lstrip("/")
                    caminho_aba = alvo if alvo.startswith("xl/") else "xl/" + alvo
                    break
        except (KeyError, ET.ParseError, AttributeError):
            pass

        if caminho_aba not in nomes:
            raise ValueError("Não encontrei a planilha dentro do arquivo.")

        compartilhadas = []
        if "xl/sharedStrings.xml" in nomes:
            raiz = ET.fromstring(arquivo.read("xl/sharedStrings.xml"))
            for si in raiz.findall(f"{NS}si"):
                compartilhadas.append(
                    "".join(t.text or "" for t in si.iter(f"{NS}t"))
                )

        aba = ET.fromstring(arquivo.read(caminho_aba))

    linhas = []
    contador = 0

    for row in aba.iter(f"{NS}row"):
        contador += 1
        numero = int(row.get("r") or contador)
        valores = {}

        for cel in row.findall(f"{NS}c"):
            coluna = _indice_coluna(cel.get("r"))
            if coluna is None:
                coluna = len(valores)

            tipo = cel.get("t")

            if tipo == "inlineStr":
                texto = "".join(t.text or "" for t in cel.iter(f"{NS}t"))
            else:
                v = cel.find(f"{NS}v")
                texto = v.text if v is not None and v.text else ""

                if tipo == "s":
                    try:
                        texto = compartilhadas[int(texto)]
                    except (ValueError, IndexError):
                        texto = ""
                elif tipo in (None, "n") and texto:
                    texto = _numero_para_texto(texto)

            valores[coluna] = texto.strip()

        if valores:
            lista = [""] * (max(valores) + 1)
            for coluna, texto in valores.items():
                lista[coluna] = texto
            linhas.append((numero, lista))

    return linhas


def _ler_csv(conteudo):
    """Lê um .csv (separado por ; , ou tabulação; UTF-8 ou Excel antigo)."""
    try:
        texto = conteudo.decode("utf-8-sig")
    except UnicodeDecodeError:
        texto = conteudo.decode("cp1252", errors="replace")

    primeira = next((l for l in texto.splitlines() if l.strip()), "")
    separador = max([";", ",", "\t"], key=primeira.count)

    leitor = csv.reader(io.StringIO(texto), delimiter=separador)

    return [
        (numero, [c.strip() for c in linha])
        for numero, linha in enumerate(leitor, start=1)
    ]


def ler_planilha(nome, conteudo):
    """Lê .xlsx ou .csv e devolve [(numero_da_linha, {campo: valor}), ...].

    A primeira linha com dados é o cabeçalho. As colunas são reconhecidas
    pelo título, em qualquer ordem.
    """
    nome = str(nome or "").lower()

    if not conteudo:
        raise ValueError("O arquivo está vazio.")

    if nome.endswith(".xls"):
        raise ValueError(
            "Arquivos .xls antigos não são aceitos. "
            "Salve a planilha como .xlsx ou .csv."
        )

    if nome.endswith(".xlsx") or conteudo[:2] == b"PK":
        linhas = _ler_xlsx(conteudo)
    else:
        linhas = _ler_csv(conteudo)

    # Ignora linhas totalmente em branco
    linhas = [
        (numero, valores) for numero, valores in linhas
        if any(str(c).strip() for c in valores)
    ]

    if not linhas:
        raise ValueError("A planilha está vazia.")

    _, cabecalho = linhas[0]
    posicoes = {}

    for indice, titulo in enumerate(cabecalho):
        chave = _chave_coluna(titulo)
        for campo, apelidos in COLUNAS_PLANILHA.items():
            if chave in apelidos and campo not in posicoes:
                posicoes[campo] = indice

    faltando = [
        rotulo for campo, rotulo in OBRIGATORIAS_PLANILHA.items()
        if campo not in posicoes
    ]

    if faltando:
        raise ValueError(
            "Não encontrei na primeira linha as colunas: "
            + ", ".join(faltando) + "."
        )

    dados = linhas[1:]

    if not dados:
        raise ValueError("A planilha tem só o cabeçalho, sem máquinas.")

    if len(dados) > LIMITE_LINHAS_IMPORTACAO:
        raise ValueError(
            f"Máximo de {LIMITE_LINHAS_IMPORTACAO} máquinas por importação."
        )

    return [
        (
            numero,
            {
                campo: (valores[i].strip() if i < len(valores) else "")
                for campo, i in posicoes.items()
            }
        )
        for numero, valores in dados
    ]


def importar_equipamentos(linhas, confirmar=False):
    """Valida as linhas da planilha e, se confirmar=True, cadastra as válidas.

    Sem confirmar, só devolve a prévia (nada é salvo). Linhas com erro são
    puladas e listadas; as válidas são gravadas todas juntas, ou nenhuma.
    Setor, modelo, fabricante e tipo novos entram nas opções de cadastro, e
    valores que só diferem em maiúsculas/minúsculas usam a grafia já cadastrada.
    """
    validas = []
    erros = []

    try:
        with _conn() as c:
            seriais_banco = {
                r[0].lower() for r in c.execute(
                    "SELECT serial_number FROM equipamentos"
                )
            }
            hosts_banco = {
                r[0].lower() for r in c.execute("""
                    SELECT hostname FROM equipamentos
                    WHERE hostname IS NOT NULL AND hostname != ''
                """)
            }

            grafias = {tipo: {} for tipo in OPCOES_TIPOS}
            for r in c.execute("SELECT tipo, nome FROM opcoes"):
                if r["tipo"] in grafias:
                    grafias[r["tipo"]][r["nome"].lower()] = r["nome"]

            seriais_planilha = {}
            hosts_planilha = {}

            for numero, linha in linhas:
                faltando = [
                    rotulo for campo, rotulo in OBRIGATORIAS_PLANILHA.items()
                    if not _limpar(linha.get(campo))
                ]

                if faltando:
                    erros.append({
                        "linha": numero,
                        "erro": "Falta preencher: " + ", ".join(faltando) + "."
                    })
                    continue

                serial = _limpar(linha.get("serial_number"))
                hostname = _limpar(linha.get("hostname"))

                if serial.lower() in seriais_banco:
                    erros.append({
                        "linha": numero,
                        "erro": f"Serial Number {serial} já está cadastrado."
                    })
                    continue

                if serial.lower() in seriais_planilha:
                    erros.append({
                        "linha": numero,
                        "erro": (
                            f"Serial Number {serial} repetido "
                            f"(igual ao da linha {seriais_planilha[serial.lower()]})."
                        )
                    })
                    continue

                if hostname and hostname.lower() in hosts_banco:
                    erros.append({
                        "linha": numero,
                        "erro": f"HostName {hostname} já está cadastrado."
                    })
                    continue

                if hostname and hostname.lower() in hosts_planilha:
                    erros.append({
                        "linha": numero,
                        "erro": (
                            f"HostName {hostname} repetido "
                            f"(igual ao da linha {hosts_planilha[hostname.lower()]})."
                        )
                    })
                    continue

                registro = {
                    "serial_number": serial,
                    "hostname": hostname,
                    "colaborador": _limpar(linha.get("colaborador")),
                }

                for tipo in OPCOES_TIPOS:
                    valor = _limpar(linha.get(tipo))
                    registro[tipo] = grafias[tipo].get(valor.lower(), valor)

                seriais_planilha[serial.lower()] = numero
                if hostname:
                    hosts_planilha[hostname.lower()] = numero

                validas.append((numero, registro))

            if confirmar:
                for _, r in validas:
                    c.execute("""
                        INSERT INTO equipamentos
                        (serial_number, hostname, colaborador, setor,
                         modelo, fabricante, tipo_equipamento)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                    """, (
                        r["serial_number"], r["hostname"], r["colaborador"],
                        r["setor"], r["modelo"], r["fabricante"],
                        r["tipo_equipamento"]
                    ))

                    for tipo in OPCOES_TIPOS:
                        c.execute(
                            "INSERT OR IGNORE INTO opcoes (tipo, nome) "
                            "VALUES (?, ?)",
                            (tipo, r[tipo])
                        )

    except sqlite3.IntegrityError:
        raise ValueError(
            "Não foi possível importar: algum Serial Number ou HostName "
            "já existe. Nada foi salvo."
        )

    return {
        "total": len(linhas),
        "validas": len(validas),
        "total_erros": len(erros),
        "erros": erros[:200],
        "importadas": len(validas) if confirmar else 0,
        "previa": [{"linha": n, **r} for n, r in validas[:8]]
    }


# ---------- Movimentações de equipamentos ----------

def movimentar(equip_id, tipo, colaborador, setor_destino,
               motivo, responsavel_operacao):

    if tipo not in TIPOS_MOVIMENTACAO:
        raise ValueError("Selecione o tipo de operação.")

    responsavel = _limpar(responsavel_operacao)

    if not responsavel:
        raise ValueError("Informe o responsável pela operação.")

    if tipo == "Devolução":
        colaborador_novo = None
        setor_novo = SETOR_TI
    else:
        colaborador_novo = _limpar(colaborador)
        setor_novo = _limpar(setor_destino)

        if not colaborador_novo or not setor_novo:
            raise ValueError(
                "Informe o colaborador responsável e o setor de destino."
            )

    with _conn() as c:
        atual = c.execute(
            "SELECT * FROM equipamentos WHERE id=?", (equip_id,)
        ).fetchone()

        if atual is None:
            raise ValueError("Equipamento não encontrado.")

        c.execute("""
            INSERT INTO movimentacoes
            (equipamento_id, tipo, responsavel_operacao, data,
             colaborador_anterior, setor_anterior,
             colaborador_novo, setor_novo, motivo)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            equip_id,
            tipo,
            responsavel,
            datetime.now().strftime("%d/%m/%Y %H:%M"),
            atual["colaborador"],
            atual["setor"],
            colaborador_novo,
            setor_novo,
            _limpar(motivo)
        ))

        c.execute("""
            UPDATE equipamentos
            SET colaborador=?, setor=?
            WHERE id=?
        """, (colaborador_novo, setor_novo, equip_id))


def historico(equip_id):
    with _conn() as c:
        rows = c.execute("""
            SELECT * FROM movimentacoes
            WHERE equipamento_id=?
            ORDER BY id DESC
        """, (equip_id,)).fetchall()

    return [_para_dict(r) for r in rows]


# ---------- Dashboard ----------

def _periodo(mes=None, ano=None):
    """Valida mês/ano (padrão: mês atual) e devolve (mes, ano, 'mm/aaaa')."""
    agora = datetime.now()

    try:
        mes = int(mes) if mes else agora.month
        ano = int(ano) if ano else agora.year
    except (TypeError, ValueError):
        raise ValueError("Período inválido.")

    if not 1 <= mes <= 12 or not 1900 <= ano <= 2999:
        raise ValueError("Período inválido.")

    return mes, ano, f"{mes:02d}/{ano}"


def resumo_dashboard(mes=None, ano=None):
    """Movimentações de máquinas no mês/ano (padrão: mês atual)."""
    _, _, periodo = _periodo(mes, ano)

    with _conn() as c:
        rows = c.execute("""
            SELECT tipo,
                   COUNT(*) AS operacoes,
                   COUNT(DISTINCT equipamento_id) AS maquinas
            FROM movimentacoes
            WHERE substr(data, 4, 7) = ?
            GROUP BY tipo
        """, (periodo,)).fetchall()

        distintas = c.execute("""
            SELECT COUNT(DISTINCT equipamento_id) FROM movimentacoes
            WHERE substr(data, 4, 7) = ?
        """, (periodo,)).fetchone()[0]

    operacoes = {r["tipo"]: r["operacoes"] for r in rows}
    maquinas = {r["tipo"]: r["maquinas"] for r in rows}

    return {
        "devolucoes": operacoes.get("Devolução", 0),
        "entregas": operacoes.get("Entrega", 0),
        "transferencias": operacoes.get("Transferência", 0),
        "operacoes": sum(operacoes.values()),
        "maquinas_movimentadas": distintas,
        "maquinas_por_tipo": {
            tipo: maquinas.get(tipo, 0) for tipo in TIPOS_MOVIMENTACAO
        }
    }


def operacoes_maquinas(mes=None, ano=None):
    """Lista as movimentações de máquinas do mês/ano."""
    _, _, periodo = _periodo(mes, ano)

    with _conn() as c:
        rows = c.execute("""
            SELECT m.data, m.tipo, e.serial_number, e.hostname,
                   m.responsavel_operacao, m.colaborador_novo,
                   m.setor_novo, m.motivo
            FROM movimentacoes m
            INNER JOIN equipamentos e ON e.id = m.equipamento_id
            WHERE substr(m.data, 4, 7) = ?
            ORDER BY m.id DESC
        """, (periodo,)).fetchall()

    return [_para_dict(r) for r in rows]


# ---------- Opções de cadastro ----------

def listar_opcoes():
    saida = {tipo: [] for tipo in OPCOES_TIPOS}

    with _conn() as c:
        rows = c.execute("""
            SELECT tipo, nome FROM opcoes
            ORDER BY nome COLLATE NOCASE
        """).fetchall()

    for r in rows:
        if r["tipo"] in saida:
            saida[r["tipo"]].append(r["nome"])

    return saida


def cadastrar_opcao(tipo, nome):
    if tipo not in OPCOES_TIPOS:
        raise ValueError("Tipo de opção inválido.")

    nome = _limpar(nome)

    if not nome:
        raise ValueError("Informe o nome.")

    try:
        with _conn() as c:
            c.execute(
                "INSERT INTO opcoes (tipo, nome) VALUES (?, ?)",
                (tipo, nome)
            )
    except sqlite3.IntegrityError:
        raise ValueError("Essa opção já está cadastrada.")


def excluir_opcao(tipo, nome):
    if tipo not in OPCOES_TIPOS:
        raise ValueError("Tipo de opção inválido.")

    with _conn() as c:
        em_uso = c.execute(
            f"""
            SELECT COUNT(*) FROM equipamentos
            WHERE {tipo} = ? COLLATE NOCASE
            """,
            (nome,)
        ).fetchone()[0]

        if em_uso:
            raise ValueError(
                f"Não dá para remover: {em_uso} máquina(s) usam “{nome}”."
            )

        c.execute(
            "DELETE FROM opcoes WHERE tipo=? AND nome=?",
            (tipo, nome)
        )


# ---------- Estoque de periféricos ----------

def listar_estoque():
    with _conn() as c:
        rows = c.execute("""
            SELECT * FROM estoque_itens
            ORDER BY nome COLLATE NOCASE
        """).fetchall()

    return [_para_dict(r) for r in rows]


def cadastrar_item_estoque(item):
    nome = _limpar(item)

    if not nome:
        raise ValueError("Informe o nome do periférico.")

    try:
        with _conn() as c:
            c.execute("""
                INSERT INTO estoque_itens (nome, quantidade, data_atualizacao)
                VALUES (?, 0, ?)
            """, (nome, datetime.now().strftime("%d/%m/%Y %H:%M")))

    except sqlite3.IntegrityError:
        raise ValueError("Esse periférico já está cadastrado.")


def editar_item_estoque(item, novo_nome, quantidade=None,
                        observacao="", responsavel=""):
    nome = _limpar(novo_nome)
    if not nome:
        raise ValueError("Informe o nome do periférico.")

    try:
        with _conn() as c:
            registro = _buscar_item(c, item)

            nova_quantidade = registro["quantidade"]
            if quantidade is not None:
                try:
                    nova_quantidade = int(quantidade)
                except (TypeError, ValueError):
                    raise ValueError("Informe uma quantidade válida.")

            if nova_quantidade < 0:
                raise ValueError("A quantidade não pode ser negativa.")

            c.execute(
                "UPDATE estoque_itens SET nome=?, data_atualizacao=? WHERE id=?",
                (
                    nome,
                    datetime.now().strftime("%d/%m/%Y %H:%M"),
                    registro["id"]
                )
            )

            if nova_quantidade != registro["quantidade"]:
                anterior = registro["quantidade"]
                c.execute(
                    "UPDATE estoque_itens SET quantidade=? WHERE id=?",
                    (nova_quantidade, registro["id"])
                )
                observacao_ajuste = _limpar(observacao)
                detalhe = f"Quantidade ajustada de {anterior} para {nova_quantidade}."
                observacao_ajuste = (
                    f"{observacao_ajuste} | {detalhe}"
                    if observacao_ajuste else detalhe
                )
                c.execute("""
                    INSERT INTO estoque_movimentacoes
                    (item_id, tipo, quantidade, destino, observacao,
                     responsavel, data)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    registro["id"],
                    "Ajuste",
                    abs(nova_quantidade - anterior),
                    "",
                    observacao_ajuste,
                    _limpar(responsavel),
                    datetime.now().strftime("%d/%m/%Y %H:%M")
                ))
    except sqlite3.IntegrityError:
        raise ValueError("Já existe um periférico com esse nome.")


def excluir_item_estoque(item):
    with _conn() as c:
        registro = _buscar_item(c, item)

        movimentacoes = c.execute("""
            SELECT COUNT(*) FROM estoque_movimentacoes
            WHERE item_id=?
        """, (registro["id"],)).fetchone()[0]

        if movimentacoes:
            raise ValueError(
                "Esse periférico possui histórico. Não é possível excluí-lo."
            )

        c.execute(
            "DELETE FROM estoque_itens WHERE id=?",
            (registro["id"],)
        )


def ajustar_quantidade_estoque(item, quantidade, observacao="",
                                responsavel=""):
    """Define uma quantidade total e registra o ajuste no histórico."""

    try:
        nova_quantidade = int(quantidade)
    except (TypeError, ValueError):
        raise ValueError("Informe uma quantidade válida.")

    if nova_quantidade < 0:
        raise ValueError("A quantidade não pode ser negativa.")

    with _conn() as c:
        registro = _buscar_item(c, item)
        anterior = registro["quantidade"]
        diferenca = nova_quantidade - anterior

        if diferenca == 0:
            raise ValueError("A quantidade informada já é a quantidade atual.")

        c.execute("""
            UPDATE estoque_itens
            SET quantidade=?, data_atualizacao=?
            WHERE id=?
        """, (
            nova_quantidade,
            datetime.now().strftime("%d/%m/%Y %H:%M"),
            registro["id"]
        ))

        observacao_ajuste = _limpar(observacao)
        detalhe = f"Quantidade ajustada de {anterior} para {nova_quantidade}."
        observacao_ajuste = (
            f"{observacao_ajuste} | {detalhe}"
            if observacao_ajuste else detalhe
        )
        c.execute("""
            INSERT INTO estoque_movimentacoes
            (item_id, tipo, quantidade, destino, observacao, responsavel, data)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            registro["id"],
            "Ajuste",
            abs(diferenca),
            "",
            observacao_ajuste,
            _limpar(responsavel),
            datetime.now().strftime("%d/%m/%Y %H:%M")
        ))


def registrar_entrada_estoque(item, quantidade, origem=""):
    quantidade = _quantidade_valida(quantidade)

    with _conn() as c:
        registro = _buscar_item(c, item)

        c.execute("""
            UPDATE estoque_itens
            SET quantidade=quantidade+?, data_atualizacao=?
            WHERE id=?
        """, (
            quantidade,
            datetime.now().strftime("%d/%m/%Y %H:%M"),
            registro["id"]
        ))

        c.execute("""
            INSERT INTO estoque_movimentacoes
            (item_id, tipo, quantidade, destino, observacao, responsavel, data)
            VALUES (?, 'Entrada', ?, ?, '', '', ?)
        """, (
            registro["id"],
            quantidade,
            _limpar(origem),
            datetime.now().strftime("%d/%m/%Y %H:%M")
        ))


def retirar_estoque(item, quantidade, setor):
    quantidade = _quantidade_valida(quantidade)
    destino = _limpar(setor)

    if not destino:
        raise ValueError("Informe o setor de destino.")

    with _conn() as c:
        registro = _buscar_item(c, item)

        if registro["quantidade"] < quantidade:
            raise ValueError(
                f"Estoque insuficiente. Quantidade disponível: {registro['quantidade']}."
            )

        c.execute("""
            UPDATE estoque_itens
            SET quantidade=quantidade-?, data_atualizacao=?
            WHERE id=?
        """, (
            quantidade,
            datetime.now().strftime("%d/%m/%Y %H:%M"),
            registro["id"]
        ))

        c.execute("""
            INSERT INTO estoque_movimentacoes
            (item_id, tipo, quantidade, destino, observacao, responsavel, data)
            VALUES (?, 'Saída', ?, ?, '', '', ?)
        """, (
            registro["id"],
            quantidade,
            destino,
            datetime.now().strftime("%d/%m/%Y %H:%M")
        ))


def registrar_movimentacao_estoque(item, tipo, quantidade,
                                   destino="", observacao="",
                                   responsavel="", motivo=""):
    """Registra entrada ou saída com motivo, setor, observação e responsável."""

    if tipo not in ("Entrada", "Saída"):
        raise ValueError("Selecione Entrada ou Saída.")

    motivos = MOTIVOS_ENTRADA if tipo == "Entrada" else MOTIVOS_SAIDA
    motivo = _limpar(motivo)

    if motivo not in motivos:
        raise ValueError(
            f"Selecione o motivo da {'entrada' if tipo == 'Entrada' else 'saída'}."
        )

    quantidade = _quantidade_valida(quantidade)

    if not _limpar(destino):
        raise ValueError(
            "Informe o setor de origem da entrada."
            if tipo == "Entrada"
            else "Informe o setor de destino da saída."
        )

    with _conn() as c:
        registro = _buscar_item(c, item)

        if tipo == "Saída" and registro["quantidade"] < quantidade:
            raise ValueError(
                f"Estoque insuficiente. Quantidade disponível: {registro['quantidade']}."
            )

        operador = "+" if tipo == "Entrada" else "-"
        c.execute(f"""
            UPDATE estoque_itens
            SET quantidade=quantidade {operador} ?,
                data_atualizacao=?
            WHERE id=?
        """, (
            quantidade,
            datetime.now().strftime("%d/%m/%Y %H:%M"),
            registro["id"]
        ))

        c.execute("""
            INSERT INTO estoque_movimentacoes
            (item_id, tipo, quantidade, destino, observacao,
             responsavel, data, motivo)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            registro["id"],
            tipo,
            quantidade,
            _limpar(destino),
            _limpar(observacao),
            _limpar(responsavel),
            datetime.now().strftime("%d/%m/%Y %H:%M"),
            motivo
        ))


def historico_estoque(mes=None, ano=None):
    """Histórico do estoque. Com mes/ano, traz só aquele período."""
    sql = """
        SELECT
            m.id,
            i.nome AS item,
            m.tipo,
            m.motivo,
            m.quantidade,
            m.destino,
            m.observacao,
            m.responsavel,
            m.data
        FROM estoque_movimentacoes m
        INNER JOIN estoque_itens i ON i.id = m.item_id
    """
    params = ()

    if mes or ano:
        _, _, periodo = _periodo(mes, ano)
        sql += " WHERE substr(m.data, 4, 7) = ?"
        params = (periodo,)

    sql += " ORDER BY m.id DESC"

    with _conn() as c:
        rows = c.execute(sql, params).fetchall()

    return {"historico": [_para_dict(r) for r in rows]}


def alertas_estoque():
    """Periféricos esgotados (0) ou com quantidade baixa (até o limite)."""
    with _conn() as c:
        rows = c.execute("""
            SELECT id, nome, quantidade FROM estoque_itens
            WHERE quantidade <= ?
            ORDER BY quantidade, nome COLLATE NOCASE
        """, (LIMITE_ESTOQUE_BAIXO,)).fetchall()

    return [
        {
            "id": r["id"],
            "nome": r["nome"],
            "quantidade": r["quantidade"],
            "situacao": "Esgotado" if r["quantidade"] <= 0 else "Atenção"
        }
        for r in rows
    ]


def resumo_estoque(mes=None, ano=None):
    """Totais de periféricos movimentados no período, por motivo e por setor."""
    _, _, periodo = _periodo(mes, ano)

    por_motivo = {m: 0 for m in MOTIVOS_SAIDA + MOTIVOS_ENTRADA}
    entradas = saidas = operacoes = 0

    with _conn() as c:
        rows = c.execute("""
            SELECT tipo, motivo, SUM(quantidade) AS total,
                   COUNT(*) AS operacoes
            FROM estoque_movimentacoes
            WHERE substr(data, 4, 7) = ? AND tipo IN ('Entrada', 'Saída')
            GROUP BY tipo, motivo
        """, (periodo,)).fetchall()

        setores_rows = c.execute("""
            SELECT COALESCE(NULLIF(TRIM(destino), ''), 'Sem setor') AS setor,
                   tipo, SUM(quantidade) AS total
            FROM estoque_movimentacoes
            WHERE substr(data, 4, 7) = ? AND tipo IN ('Entrada', 'Saída')
            GROUP BY setor, tipo
        """, (periodo,)).fetchall()

    for r in rows:
        total = r["total"] or 0
        operacoes += r["operacoes"]

        if r["tipo"] == "Entrada":
            entradas += total
        else:
            saidas += total

        if r["motivo"] in por_motivo:
            por_motivo[r["motivo"]] += total

    setores = {}
    for r in setores_rows:
        item = setores.setdefault(
            r["setor"], {"setor": r["setor"], "entradas": 0, "saidas": 0}
        )
        chave = "entradas" if r["tipo"] == "Entrada" else "saidas"
        item[chave] += r["total"] or 0

    por_setor = sorted(
        setores.values(),
        key=lambda x: (-(x["entradas"] + x["saidas"]), x["setor"].lower())
    )

    return {
        "por_motivo": por_motivo,
        "entradas": entradas,
        "saidas": saidas,
        "operacoes": operacoes,
        "por_setor": por_setor
    }


def anos_disponiveis():
    """Anos disponíveis no filtro, do mais novo ao mais antigo."""
    anos = set(range(1900, 2036))

    with _conn() as c:
        rows = c.execute("""
            SELECT DISTINCT substr(data, 7, 4) AS ano FROM movimentacoes
            UNION
            SELECT DISTINCT substr(data, 7, 4) AS ano FROM estoque_movimentacoes
        """).fetchall()

    for r in rows:
        if r["ano"] and str(r["ano"]).isdigit():
            anos.add(int(r["ano"]))

    return sorted(anos, reverse=True)


def painel_dashboard(mes=None, ano=None):
    """Tudo o que a Visão geral mostra para o mês/ano escolhido."""
    mes, ano, _ = _periodo(mes, ano)

    return {
        "periodo": {"mes": mes, "ano": ano},
        "anos": anos_disponiveis(),
        "movimentacoes_mes": resumo_dashboard(mes, ano),
        "operacoes_maquinas": operacoes_maquinas(mes, ano),
        "alertas": alertas_estoque()
    }


def painel_estoque(mes=None, ano=None):
    """Resumo, gráficos e histórico do estoque para o mês/ano escolhido."""
    mes, ano, _ = _periodo(mes, ano)

    return {
        "periodo": {"mes": mes, "ano": ano},
        "anos": anos_disponiveis(),
        "estoque": resumo_estoque(mes, ano),
        "operacoes_estoque": historico_estoque(mes, ano)["historico"]
    }