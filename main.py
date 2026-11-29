"""TechTrack – abre o sistema no navegador, sem Flask, sem Jinja e sem instalar nada.

Este arquivo usa apenas a biblioteca padrão do Python. Ele serve a página
index.html e responde às chamadas dela, que por sua vez usam as funções do
data.py (nenhum SQL fica aqui).

Acesso protegido por login: só os usuários da lista USUARIOS entram.
Não existe cadastro nem redefinição de senha; novos acessos são criados
pelo administrador, editando a lista USUARIOS abaixo.

Como rodar:  python main.py
(para encerrar, feche esta janela ou use Ctrl+C)
"""
import base64
import binascii
import hashlib
import hmac
import json
import re
import secrets
import time
import traceback
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import data

PASTA = Path(__file__).parent
ENDERECO = "0.0.0.0"
PORTA = int(os.environ.get("PORT", 8080))

# ---------- Acessos ----------
# Chave = usuário (em minúsculas); valor = SHA-256 da senha.
# Para criar/alterar um acesso, gere o hash com:
#   python -c "import hashlib; print(hashlib.sha256('NOVA_SENHA'.encode()).hexdigest())"
# Os três hashes abaixo correspondem à senha atual (12345).
HASH_12345 = "5994471abb01112afcc18159f6cc74b4f511b99806da59b3caf5a9c173cacfc5"
USUARIOS = {
    "larissa.tech": HASH_12345,
    "gustavo.tech": HASH_12345,
    "nicollas.tech": HASH_12345,
    "teste.tech": HASH_12345,
}
NOMES = {
    "larissa.tech": "Larissa.tech",
    "gustavo.tech": "Gustavo.tech",
    "nicollas.tech": "Nicollas.tech",
    "teste.tech": "Teste.tech",
}

DURACAO_SESSAO = 8 * 60 * 60      # 8 horas
MAX_TENTATIVAS = 5                # erros seguidos antes de bloquear
BLOQUEIO_SEGUNDOS = 5 * 60        # bloqueio de 5 minutos
LIMITE_PLANILHA = 15 * 1024 * 1024  # tamanho máximo da requisição de importação

SESSOES = {}     # token -> (usuario, expira_em)
TENTATIVAS = {}  # ip -> (erros, bloqueado_ate)


class Handler(BaseHTTPRequestHandler):
    server_version = "TechTrack"

    def log_message(self, *args):  # deixa o terminal limpo
        pass

    # ----- respostas -----

    def _responder(self, corpo, tipo, status=200, cabecalhos=None):
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        for nome, valor in (cabecalhos or []):
            self.send_header(nome, valor)
        self.end_headers()
        self.wfile.write(corpo)

    def _json(self, dados, status=200, cabecalhos=None):
        corpo = json.dumps(dados, ensure_ascii=False).encode("utf-8")
        self._responder(corpo, "application/json; charset=utf-8", status, cabecalhos)

    def _ler_json(self):
        tamanho = int(self.headers.get("Content-Length") or 0)
        bruto = self.rfile.read(tamanho) if tamanho else b"{}"
        return json.loads(bruto or b"{}")

    def _executar(self, acao, *args):
        """Roda uma função do data.py e devolve {ok: true} ou {ok: false, erro: ...}."""
        try:
            acao(*args)
        except ValueError as erro:
            return self._json({"ok": False, "erro": str(erro)})
        self._json({"ok": True})

    # ----- autenticação -----

    def _token(self):
        # O token fica no sessionStorage da aba: cada aba nova precisa fazer login
        auth = self.headers.get("Authorization", "")
        return auth[7:].strip() if auth.startswith("Bearer ") else None

    def _usuario_logado(self):
        token = self._token()
        sessao = SESSOES.get(token) if token else None
        if not sessao:
            return None
        if sessao[1] < time.time():
            SESSOES.pop(token, None)
            return None
        return sessao[0]

    def _login(self):
        ip = self.client_address[0]
        erros, bloqueado_ate = TENTATIVAS.get(ip, (0, 0))
        if bloqueado_ate > time.time():
            minutos = int((bloqueado_ate - time.time()) // 60) + 1
            return self._json({"ok": False, "erro": f"Muitas tentativas. Tente novamente em {minutos} min."}, 429)

        f = self._ler_json()
        usuario = str(f.get("usuario") or "").strip().lower()
        senha = str(f.get("senha") or "")
        hash_enviado = hashlib.sha256(senha.encode("utf-8")).hexdigest()
        hash_esperado = USUARIOS.get(usuario, "")
        ok = bool(hash_esperado) and hmac.compare_digest(hash_esperado, hash_enviado)

        if not ok:
            erros += 1
            bloqueio = time.time() + BLOQUEIO_SEGUNDOS if erros >= MAX_TENTATIVAS else 0
            TENTATIVAS[ip] = (0 if bloqueio else erros, bloqueio)
            return self._json({"ok": False, "erro": "Usuário ou senha inválidos."}, 401)

        TENTATIVAS.pop(ip, None)
        token = secrets.token_urlsafe(32)
        SESSOES[token] = (usuario, time.time() + DURACAO_SESSAO)
        self._json({"ok": True, "usuario": NOMES.get(usuario, usuario), "token": token})

    def _logout(self):
        SESSOES.pop(self._token(), None)
        self._json({"ok": True})

    # ----- rotas -----

    def _tratar(self, metodo):
        try:
            url = urlparse(self.path)
            caminho = url.path

            # Toda aba nova abre na tela de login
            if metodo == "GET" and caminho in ("/", "/index.html", "/login.html"):
                pagina = (PASTA / "login.html").read_bytes()
                return self._responder(pagina, "text/html; charset=utf-8")

            # O sistema só é entregue a quem tem uma sessão válida
            if metodo == "GET" and caminho == "/sistema":
                if not self._usuario_logado():
                    return self._json({"ok": False, "erro": "Sessão expirada. Entre novamente."}, 401)
                pagina = (PASTA / "index.html").read_bytes()
                return self._responder(pagina, "text/html; charset=utf-8")

            if metodo == "POST" and caminho == "/api/login":
                return self._login()

            if metodo == "POST" and caminho == "/api/logout":
                return self._logout()

            # Tudo que sobrar em /api exige estar logado
            usuario = None
            if caminho.startswith("/api/"):
                usuario = self._usuario_logado()
                if not usuario:
                    return self._json({"ok": False, "erro": "Sessão expirada. Entre novamente."}, 401)

                if metodo == "GET" and caminho == "/api/me":
                    return self._json({"ok": True, "usuario": NOMES.get(usuario, usuario)})

            if metodo == "GET" and caminho == "/api/config":
                return self._json({
                    "ok": True,
                    "tipos": data.TIPOS_MOVIMENTACAO,
                    "setor_ti": data.SETOR_TI,
                    "motivos_entrada": data.MOTIVOS_ENTRADA,
                    "motivos_saida": data.MOTIVOS_SAIDA,
                    "limite_estoque": data.LIMITE_ESTOQUE_BAIXO,
                    "usuario": NOMES.get(usuario, usuario),
                })

            # ----- equipamentos -----

            if caminho == "/api/equipamentos":
                if metodo == "GET":
                    params = parse_qs(url.query)
                    busca = params.get("busca", [""])[0]
                    filtro = params.get("filtro", ["todos"])[0]
                    return self._json({"ok": True, "equipamentos": data.listar(busca, filtro)})
                if metodo == "POST":
                    f = self._ler_json()
                    return self._executar(
                        data.criar,
                        f.get("serial_number"), f.get("hostname"),
                        f.get("colaborador"), f.get("setor"),
                        f.get("modelo"), f.get("fabricante"), f.get("tipo_equipamento"),
                    )

            # Cadastro em massa a partir de planilha (.xlsx ou .csv)
            if caminho == "/api/equipamentos/importar" and metodo == "POST":
                if int(self.headers.get("Content-Length") or 0) > LIMITE_PLANILHA:
                    return self._json({"ok": False, "erro": "Planilha muito grande (máximo de cerca de 10 MB)."})
                f = self._ler_json()
                try:
                    conteudo = base64.b64decode(f.get("conteudo") or "", validate=False)
                except (binascii.Error, ValueError):
                    return self._json({"ok": False, "erro": "Não foi possível ler o arquivo enviado."})
                try:
                    linhas = data.ler_planilha(f.get("nome"), conteudo)
                    resultado = data.importar_equipamentos(linhas, bool(f.get("confirmar")))
                except ValueError as erro:
                    return self._json({"ok": False, "erro": str(erro)})
                return self._json({"ok": True, **resultado})

            m = re.fullmatch(r"/api/equipamentos/(\d+)", caminho)
            if m:
                equip_id = int(m.group(1))
                if metodo == "PUT":
                    f = self._ler_json()
                    return self._executar(
                        data.atualizar, equip_id,
                        f.get("serial_number"), f.get("hostname"),
                        f.get("colaborador"), f.get("setor"),
                        f.get("modelo"), f.get("fabricante"), f.get("tipo_equipamento"),
                    )
                if metodo == "DELETE":
                    return self._executar(data.excluir, equip_id)

            m = re.fullmatch(r"/api/equipamentos/(\d+)/movimentar", caminho)
            if m and metodo == "POST":
                f = self._ler_json()
                return self._executar(
                    data.movimentar, int(m.group(1)),
                    f.get("tipo"), f.get("colaborador"), f.get("setor_destino"),
                    f.get("motivo"), f.get("responsavel_operacao"),
                )

            m = re.fullmatch(r"/api/equipamentos/(\d+)/historico", caminho)
            if m and metodo == "GET":
                return self._json({"ok": True, "historico": data.historico(int(m.group(1)))})

            # ----- opções de cadastro (setor, modelo, fabricante, tipo de máquina) -----

            if caminho == "/api/opcoes":
                if metodo == "GET":
                    return self._json({"ok": True, "opcoes": data.listar_opcoes()})
                if metodo == "POST":
                    f = self._ler_json()
                    return self._executar(data.cadastrar_opcao, f.get("tipo"), f.get("nome"))

            if caminho == "/api/opcoes/excluir" and metodo == "POST":
                f = self._ler_json()
                return self._executar(data.excluir_opcao, f.get("tipo"), f.get("nome"))

            # ----- dashboard -----

            if metodo == "GET" and caminho == "/api/dashboard":
                params = parse_qs(url.query)
                try:
                    mes = int(params.get("mes", ["0"])[0] or 0) or None
                    ano = int(params.get("ano", ["0"])[0] or 0) or None
                    painel = data.painel_dashboard(mes, ano)
                except ValueError as erro:
                    return self._json({"ok": False, "erro": str(erro)})
                return self._json({"ok": True, **painel})

            # ----- estoque de periféricos -----

            if caminho == "/api/estoque/painel" and metodo == "GET":
                params = parse_qs(url.query)
                try:
                    mes = int(params.get("mes", ["0"])[0] or 0) or None
                    ano = int(params.get("ano", ["0"])[0] or 0) or None
                    painel = data.painel_estoque(mes, ano)
                except ValueError as erro:
                    return self._json({"ok": False, "erro": str(erro)})
                return self._json({"ok": True, **painel})

            if caminho == "/api/estoque" and metodo == "GET":
                return self._json({"ok": True, "itens": data.listar_estoque()})

            if caminho == "/api/estoque/itens" and metodo == "POST":
                f = self._ler_json()
                return self._executar(data.cadastrar_item_estoque, f.get("item"))

            if caminho == "/api/estoque/itens/editar" and metodo == "POST":
                f = self._ler_json()
                return self._executar(
                    data.editar_item_estoque,
                    f.get("item"), f.get("nome"), f.get("quantidade"),
                    f.get("observacao"), f.get("responsavel"),
                )

            if caminho == "/api/estoque/itens/excluir" and metodo == "POST":
                f = self._ler_json()
                return self._executar(data.excluir_item_estoque, f.get("item"))

            if caminho == "/api/estoque/ajustar" and metodo == "POST":
                f = self._ler_json()
                return self._executar(
                    data.ajustar_quantidade_estoque,
                    f.get("item"), f.get("quantidade"),
                    f.get("observacao"), f.get("responsavel"),
                )

            if caminho == "/api/estoque/movimentar" and metodo == "POST":
                f = self._ler_json()
                return self._executar(
                    data.registrar_movimentacao_estoque,
                    f.get("item"), f.get("tipo"), f.get("quantidade"),
                    f.get("destino"), f.get("observacao"), f.get("responsavel"),
                    f.get("motivo"),
                )

            # Rotas antigas, mantidas por compatibilidade
            if caminho == "/api/estoque/entrada" and metodo == "POST":
                f = self._ler_json()
                return self._executar(data.registrar_entrada_estoque, f.get("item"), f.get("quantidade"), f.get("origem"))

            if caminho == "/api/estoque/retirar" and metodo == "POST":
                f = self._ler_json()
                return self._executar(data.retirar_estoque, f.get("item"), f.get("quantidade"), f.get("setor"))

            if caminho == "/api/estoque/historico" and metodo == "GET":
                return self._json({"ok": True, **data.historico_estoque()})

            self._json({"ok": False, "erro": "Página não encontrada."}, 404)
        except Exception:
            traceback.print_exc()
            self._json({"ok": False, "erro": "Erro inesperado no TechTrack. Veja a janela do programa."}, 500)

    def do_GET(self):
        self._tratar("GET")

    def do_POST(self):
        self._tratar("POST")

    def do_PUT(self):
        self._tratar("PUT")

    def do_DELETE(self):
        self._tratar("DELETE")


def main():
    for arquivo in ("index.html", "login.html"):
        if not (PASTA / arquivo).exists():
            raise SystemExit(f"Não encontrei o {arquivo} na mesma pasta do main.py.")

    data.init_db()

    servidor = ThreadingHTTPServer((ENDERECO, PORTA), Handler)

    print(f"TechTrack rodando na porta {PORTA}")

    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        print("\nTechTrack encerrado.")
    finally:
        servidor.server_close()


if __name__ == "__main__":
    main()