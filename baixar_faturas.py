"""Download das faturas da Energisa e envio para a pasta de rede (SMB).

Um único script para Windows, Linux e Docker: tudo que muda entre os ambientes
vem do .env (veja .env.example).

Uso:
    python baixar_faturas.py                     # execução normal
    python baixar_faturas.py --mes 10 --ano 2026 # período específico
    python baixar_faturas.py --sem-smb           # não envia nem limpa a pasta de rede
    python baixar_faturas.py --uc 5563865        # só uma UC (pode repetir --uc)
    python baixar_faturas.py --checar-email      # só mostra para qual e-mail o código iria
    python baixar_faturas.py --simular-limpeza   # lista o que seria apagado no SMB, sem apagar
"""
import argparse
import fnmatch
import logging
import os
import re
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

import msal
import requests
from curl_cffi import requests as curl_requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

import email_uc  # noqa: E402  (lê o .env ao ser importado)


def _env_int(nome, padrao):
    try:
        return int(os.getenv(nome, padrao))
    except ValueError:
        return padrao


def _env_bool(nome, padrao):
    return os.getenv(nome, str(padrao)).strip().lower() in ("1", "true", "sim", "yes")


DOCUMENTO = os.getenv("ENERGISA_DOCUMENTO", "10425282000122")
FATURAS_DIR = Path(os.getenv("FATURAS_DIR") or BASE_DIR / "faturas")
LOG_DIR = Path(os.getenv("LOG_DIR") or BASE_DIR / "logs")
DOWNLOAD_THREADS = _env_int("DOWNLOAD_THREADS", 5)
DOWNLOAD_TENTATIVAS = _env_int("DOWNLOAD_TENTATIVAS", 3)
ENVIAR_SMB = _env_bool("ENVIAR_SMB", True)
SMB_RETENCAO_DIAS = _env_int("SMB_RETENCAO_DIAS", 60)
SMB_LIMPEZA_PADRAO = os.getenv("SMB_LIMPEZA_PADRAO", "Data_*.pdf")
CODIGO_TIMEOUT_S = _env_int("CODIGO_TIMEOUT_S", 180)
CODIGO_ESPERA_INICIAL_S = _env_int("CODIGO_ESPERA_INICIAL_S", 10)

REMETENTE_CODIGO = "sistemas@sac.energisa.com.br"
ASSUNTO_CODIGO = os.getenv("BOT_EMAIL_SUBJECT", "Código de segurança da Energisa")


class ErroFatal(Exception):
    """Erro que interrompe a execução (gera e-mail de alerta)."""


def configurar_logs():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    arquivo = LOG_DIR / f"{datetime.now():%d-%m-%Y}_downloads_faturas_energisa.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s",
        handlers=[logging.FileHandler(arquivo, encoding="utf-8"), logging.StreamHandler()],
    )
    # o smbprotocol é muito verboso em INFO
    logging.getLogger("smbprotocol").setLevel(logging.WARNING)


def periodo_referencia(hoje=None):
    """Até o dia 9 baixa a fatura do mês anterior; a partir do dia 10, a do mês atual."""
    hoje = hoje or datetime.now()
    if hoje.day < 10:
        ref = hoje.replace(day=1) - timedelta(days=1)
    else:
        ref = hoje
    return ref.year, ref.month


def nome_arquivo_fatura(ano, mes, codigo_empresa, cdc, digito):
    return f"Data_{ano}-{mes:02d}_UC_{codigo_empresa}{cdc}{digito}.pdf"


# --------------------------------------------------------------------------- Energisa
class EnergisaAutomacao:
    BASE_URL = "https://servicos.energisa.com.br"
    IMPERSONATE = "chrome110"
    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Content-Type": "application/json",
    }

    # E-mail que deve receber o código de segurança (a Energisa mostra mascarado: "faturas*@bomfuturo.com.br")
    EMAIL_CODIGO_PREFIXO = os.getenv("ENERGISA_EMAIL_CODIGO_PREFIXO", "faturas")
    EMAIL_CODIGO_DOMINIO = os.getenv("ENERGISA_EMAIL_CODIGO_DOMINIO", "bomfuturo.com.br")

    def __init__(self, documento):
        self.documento = documento
        self.session = curl_requests.Session()
        self.session.headers.update(self.HEADERS)
        self.access_token = None
        self.udk_token = self.utk_token = self.refresh_token = self.retk_token = ""
        self.unidades = []
        self.erros = {}
        self._erros_lock = threading.Lock()
        self._local = threading.local()

    # ---------------- login
    def login(self):
        logging.info("Iniciando login automático...")
        self._obter_cookies_e_token()
        unidade = self.encontrar_unidade_do_email()
        # token do Graph antes de pedir o código: se o Graph falhar, nenhum código é desperdiçado
        graph_token = self._obter_token_graph()
        # e-mails de código que já estavam na caixa (de execuções anteriores ou de outro script)
        ja_existentes = {e.get("id") for e in self._buscar_emails(graph_token, self._iso(minutos_atras=30))
                         if self._is_email_valido(e)}
        pedido_em = datetime.now(timezone.utc)
        self._solicitar_codigo(unidade)
        codigo = self._buscar_codigo_seguranca(graph_token, pedido_em, ja_existentes)
        self._validar_codigo(codigo)
        logging.info("Login concluído com sucesso.")
        self.unidades = self._consultar_unidades()

    def _tokens(self):
        return {"ate": self.access_token or "", "udk": self.udk_token, "utk": self.utk_token,
                "refreshToken": self.refresh_token, "retk": self.retk_token}

    def _obter_cookies_e_token(self):
        try:
            self.session.get(f"{self.BASE_URL}/login", timeout=15, impersonate=self.IMPERSONATE)
            resp = self.session.get(f"{self.BASE_URL}/api/auth", timeout=15, impersonate=self.IMPERSONATE)
            dados = resp.json()
        except Exception as e:
            raise ErroFatal(f"Falha ao acessar o site da Energisa: {e}") from e
        if not dados.get("autenticated"):
            raise ErroFatal(f"Energisa não devolveu token de acesso: HTTP {resp.status_code} {resp.text[:300]}")
        self.access_token = dados.get("accessTokenEnergisa")
        logging.info("Token de acesso obtido")

    def encontrar_unidade_do_email(self):
        """Devolve a UC/posição cuja opção de e-mail é EMAIL_CODIGO_PREFIXO*@EMAIL_CODIGO_DOMINIO.
        Essa consulta não dispara envio de e-mail."""
        if not self.access_token:
            self._obter_cookies_e_token()
        try:
            resp = self.session.post(
                f"{self.BASE_URL}/api/clientes/Cliente/CpfCnpjNaoAutenticado",
                params={"doc": self.documento}, json=self._tokens(), timeout=20, impersonate=self.IMPERSONATE,
            )
            opcoes = ((resp.json().get("infos") or {}).get("objeto") or {}).get("emails") or []
        except Exception as e:
            raise ErroFatal(f"Falha ao consultar os e-mails cadastrados na Energisa: {e}") from e

        prefixo = self.EMAIL_CODIGO_PREFIXO.lower()
        dominio = "@" + self.EMAIL_CODIGO_DOMINIO.lower()
        disponiveis = []
        for uc in opcoes:
            for item in uc.get("endereco") or []:
                endereco = (item.get("endereco") or "").lower()
                disponiveis.append(f"UC {uc.get('cdc')} pos {item.get('posicaoDoEmail')}: {endereco}")
                local = endereco.split("@")[0].rstrip("*")
                # "faturas*@bomfuturo.com.br" -> local = "faturas"
                if endereco.endswith(dominio) and local.startswith(prefixo):
                    unidade = {
                        "codigoEmpresaWeb": str(uc.get("codigoEmpresaWeb")),
                        "cdc": str(uc.get("cdc")),
                        "digitoVerificador": str(uc.get("digitoVerificador")),
                        "posicao": str(item.get("posicaoDoEmail", 0)),
                    }
                    logging.info(f"Código será enviado para {endereco} (UC {unidade['cdc']}-"
                                 f"{unidade['digitoVerificador']}, posição {unidade['posicao']})")
                    return unidade
        raise ErroFatal(
            f"Nenhuma opção de e-mail '{prefixo}*{dominio}' no cadastro da Energisa para o documento "
            f"{self.documento}; o código iria para outro endereço. Opções disponíveis: "
            + (" | ".join(disponiveis) or "nenhuma")
        )

    def _solicitar_codigo(self, unidade):
        try:
            resp = self.session.post(
                f"{self.BASE_URL}/api/autenticacao/CodigoSeguranca/EmailPorUC",
                params=unidade, json=self._tokens(), timeout=15, impersonate=self.IMPERSONATE,
            )
        except Exception as e:
            raise ErroFatal(f"Falha ao solicitar código de segurança: {e}") from e
        logging.info(f"Solicitação de código: HTTP {resp.status_code} | {resp.text[:300]}")
        try:
            errored = resp.json().get("errored", False)
        except ValueError:
            errored = True
        if not resp.ok or errored:
            raise ErroFatal(f"Energisa recusou o envio do código: HTTP {resp.status_code} {resp.text[:300]}")

    @staticmethod
    def _iso(momento=None, minutos_atras=0, segundos_atras=0):
        momento = (momento or datetime.now(timezone.utc)) - timedelta(minutes=minutos_atras, seconds=segundos_atras)
        return momento.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _buscar_codigo_seguranca(self, graph_token, pedido_em, ja_existentes):
        """Procura o e-mail do código que chegou DEPOIS do pedido (ignora os que já estavam na caixa)."""
        logging.info(f"Aguardando {CODIGO_ESPERA_INICIAL_S}s antes de procurar o código "
                     f"({len(ja_existentes)} e-mail(s) de código antigos serão ignorados)...")
        time.sleep(CODIGO_ESPERA_INICIAL_S)
        # pequena folga só para diferença de relógio; os e-mails antigos já são excluídos pelo id
        filtro_data = self._iso(pedido_em, segundos_atras=30)
        limite = time.monotonic() + CODIGO_TIMEOUT_S
        tentativa = 0
        while time.monotonic() < limite:
            tentativa += 1
            for email in self._buscar_emails(graph_token, filtro_data):
                if email.get("id") in ja_existentes:
                    continue
                if self._is_email_valido(email):
                    codigo = self._extrair_codigo_html(email.get("body", {}).get("content", ""))
                    if codigo:
                        logging.info(f"Código encontrado na tentativa {tentativa} "
                                     f"(e-mail recebido em {email.get('receivedDateTime')})")
                        return codigo
            time.sleep(5)
        raise ErroFatal(f"Código de segurança não chegou na caixa {os.getenv('BOT_USER_EMAIL')} "
                        f"em {CODIGO_TIMEOUT_S}s.")

    def _obter_token_graph(self):
        try:
            app = msal.ConfidentialClientApplication(
                client_id=os.getenv("GRAPH_CLIENT_ID"),
                authority=f"https://login.microsoftonline.com/{os.getenv('GRAPH_TENANT_ID')}",
                client_credential=os.getenv("GRAPH_CLIENT_SECRET"),
            )
            resultado = app.acquire_token_for_client(scopes=["https://graph.microsoft.com/.default"])
        except Exception as e:
            raise ErroFatal(f"Erro ao obter token do Microsoft Graph: {e}") from e
        token = resultado.get("access_token")
        if not token:
            raise ErroFatal(f"Microsoft Graph recusou as credenciais: {resultado.get('error')} - "
                            f"{resultado.get('error_description', '')[:300]}")
        logging.info("Token Graph obtido com sucesso.")
        return token

    def _buscar_emails(self, token, recebido_desde):
        url = (f"https://graph.microsoft.com/v1.0/users/{os.getenv('BOT_USER_EMAIL')}"
               f"/mailFolders/{os.getenv('BOT_EMAIL_FOLDER', 'Inbox')}/messages")
        params = {
            "$select": "id,subject,receivedDateTime,body,from",
            "$filter": f"receivedDateTime ge {recebido_desde}",
            "$orderby": "receivedDateTime desc",
            "$top": 10,
        }
        try:
            resp = requests.get(url, headers={"Authorization": f"Bearer {token}"}, params=params, timeout=20)
            if not resp.ok:
                logging.warning(f"Graph respondeu HTTP {resp.status_code}: {resp.text[:300]}")
                return []
            return resp.json().get("value", [])
        except Exception as e:
            logging.warning(f"Falha ao ler e-mails no Graph: {e}")
            return []

    @staticmethod
    def _is_email_valido(email):
        remetente = email.get("from", {}).get("emailAddress", {}).get("address", "").lower()
        assunto = email.get("subject", "").lower()
        return remetente == REMETENTE_CODIGO and ASSUNTO_CODIGO.lower() in assunto

    @staticmethod
    def _extrair_codigo_html(html):
        digitos = re.findall(r"<td><div[^>]*><p[^>]*>(\d)</p></div></td>", html)
        if len(digitos) >= 4:
            return "".join(digitos[:4])
        texto = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))
        match = re.search(r"código de segurança[^\d]*(\d)\s*(\d)\s*(\d)\s*(\d)", texto, re.IGNORECASE)
        return "".join(match.groups()) if match else None

    def _validar_codigo(self, codigo):
        try:
            resp = self.session.post(
                f"{self.BASE_URL}/api/autenticacao/UsuarioClienteEnergisa/Autenticacao/PorCpfCnpj",
                params={"doc": self.documento, "codigoSegurancaRecebido": codigo},
                timeout=15, impersonate=self.IMPERSONATE,
            )
            dados = resp.json()
        except Exception as e:
            raise ErroFatal(f"Falha ao validar o código de segurança: {e}") from e
        infos = dados.get("infos") or {}
        if dados.get("errored") and "logado com sucesso" not in str(infos.get("message", "")).lower():
            raise ErroFatal(f"Energisa recusou o código de segurança: {resp.text[:300]}")
        self.udk_token = infos.get("udk", "")
        self.utk_token = infos.get("utk", "")
        self.refresh_token = infos.get("refreshToken", "")
        self.retk_token = infos.get("retk", "")
        logging.info("Token da Energisa validado")

    def _consultar_unidades(self):
        try:
            resp = self.session.post(
                f"{self.BASE_URL}/api/usuarios/UnidadeConsumidora",
                params={"doc": self.documento}, json=self._tokens(), timeout=15, impersonate=self.IMPERSONATE,
            )
            corpo = resp.json()
        except Exception as e:
            raise ErroFatal(f"Erro ao consultar unidades consumidoras: {e}") from e

        dados = corpo.get("infos") if isinstance(corpo, dict) else corpo
        if isinstance(dados, dict):
            # algumas respostas vêm como {"infos": {"objeto": [...]}} ou similar
            dados = next((v for v in dados.values() if isinstance(v, list)), dados)
        if not isinstance(dados, list):
            raise ErroFatal(f"Resposta inesperada ao consultar unidades: HTTP {resp.status_code} | "
                            f"{resp.text[:500]}")
        dados = [uc for uc in dados if isinstance(uc, dict)]

        unidades = []
        for uc in dados:
            if not uc.get("ucAtiva"):
                continue
            unidade = {
                "cdc": uc.get("numeroUc"),
                "digitoVerificadorCdc": uc.get("digitoVerificador"),
                "codigoEmpresaWeb": uc.get("codigoEmpresaWeb"),
                "nome": uc.get("nomeTitular"),
            }
            unidades.append(unidade)
            logging.info(f"  UC: {unidade['codigoEmpresaWeb']}/{unidade['cdc']}-"
                         f"{unidade['digitoVerificadorCdc']} | {unidade['nome']}")
        logging.info(f"{len(unidades)} unidades ativas de {len(dados)} encontradas")
        if not unidades:
            raise ErroFatal(f"Nenhuma unidade consumidora ativa retornada: {resp.text[:300]}")
        return unidades

    # ---------------- download
    def _sessao_da_thread(self):
        """curl_cffi.Session não é thread-safe: cada thread usa a sua, com os cookies do login."""
        if not hasattr(self._local, "session"):
            s = curl_requests.Session(cookies=self.session.cookies.get_dict())
            s.headers.update(self.HEADERS)
            self._local.session = s
        return self._local.session

    def _registrar_erro(self, chave, mensagem):
        with self._erros_lock:
            self.erros[chave] = mensagem

    def baixar_fatura(self, unidade, ano, mes):
        cdc, digito, empresa = unidade["cdc"], unidade["digitoVerificadorCdc"], unidade["codigoEmpresaWeb"]
        chave = f"{empresa}{cdc}-{digito}"
        payload = {
            "codigoEmpresaWeb": int(empresa), "cdc": int(cdc), "digitoVerificadorCdc": int(digito),
            "ano": int(ano), "mes": int(mes), "cdcRed": None, "fatura": 0, **self._tokens(),
        }
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": self.BASE_URL,
            "Referer": f"{self.BASE_URL}/segunda-via",
        }
        ultimo_erro = ""
        for tentativa in range(1, DOWNLOAD_TENTATIVAS + 1):
            try:
                resp = self._sessao_da_thread().post(
                    f"{self.BASE_URL}/api/clientes/SegundaVia/Download",
                    json=payload, headers=headers, timeout=60, impersonate=self.IMPERSONATE,
                )
                if resp.status_code == 200 and resp.content.startswith(b"%PDF"):
                    destino = FATURAS_DIR / nome_arquivo_fatura(ano, mes, empresa, cdc, digito)
                    destino.write_bytes(resp.content)
                    logging.info(f"UC {chave}: PDF salvo em {destino.name}")
                    return destino
                ultimo_erro = f"Erro {resp.status_code}: {resp.text[:1000]}"
                # 412 = não existe boleto para o período; tentar de novo não adianta
                if resp.status_code == 412:
                    break
            except Exception as e:
                ultimo_erro = f"Exceção: {e}"
            logging.warning(f"UC {chave}: tentativa {tentativa}/{DOWNLOAD_TENTATIVAS} falhou - {ultimo_erro[:200]}")
            if tentativa < DOWNLOAD_TENTATIVAS:
                time.sleep(5 * tentativa)
        logging.error(f"UC {chave}: fatura não baixada - {ultimo_erro[:300]}")
        self._registrar_erro(chave, ultimo_erro)
        return None

    def baixar_todas(self, ano, mes, filtro_uc=None):
        unidades = [u for u in self.unidades if not filtro_uc or str(u["cdc"]) in filtro_uc]
        if not unidades:
            raise ErroFatal(f"Nenhuma unidade para baixar (filtro: {filtro_uc}).")
        FATURAS_DIR.mkdir(parents=True, exist_ok=True)
        logging.info(f"Baixando faturas de {mes:02d}/{ano} para {len(unidades)} unidades "
                     f"({DOWNLOAD_THREADS} por vez)...")
        baixadas = []
        with ThreadPoolExecutor(max_workers=DOWNLOAD_THREADS, thread_name_prefix="download") as pool:
            futuros = [pool.submit(self.baixar_fatura, u, ano, mes) for u in unidades]
            for futuro in as_completed(futuros):
                arquivo = futuro.result()
                if arquivo:
                    baixadas.append(arquivo)
        logging.info(f"TOTAL: {len(baixadas)}/{len(unidades)} faturas baixadas")
        return baixadas


# --------------------------------------------------------------------------- arquivos locais
def limpar_faturas_locais(ano, mes):
    """Remove da pasta local as faturas de outros períodos (substitui o antigo `sudo rm -rf`)."""
    if not FATURAS_DIR.exists():
        return
    manter = f"Data_{ano}-{mes:02d}_"
    removidos = 0
    for arquivo in FATURAS_DIR.glob("Data_*.pdf"):
        if not arquivo.name.startswith(manter):
            arquivo.unlink()
            removidos += 1
    if removidos:
        logging.info(f"{removidos} faturas de períodos anteriores removidas de {FATURAS_DIR}")


# --------------------------------------------------------------------------- pasta de rede (SMB)
def sincronizar_smb(ano, mes, simular_limpeza=False):
    """Envia as faturas do período para o compartilhamento e apaga as antigas.
    A conexão é aberta uma vez e sempre fechada no final, mesmo com erro."""
    import smbclient

    server, user, senha, share = (os.getenv(v) for v in ("SMB_SERVER", "SMB_USER", "SMB_PASSWORD", "SMB_SHARE"))
    faltando = [n for n, v in zip(("SMB_SERVER", "SMB_USER", "SMB_PASSWORD", "SMB_SHARE"),
                                  (server, user, senha, share)) if not v]
    if faltando:
        raise ErroFatal(f"Variáveis de SMB ausentes no .env: {', '.join(faltando)}")

    raiz = f"\\\\{server}\\{share.strip(chr(92) + '/')}"
    arquivos = sorted(FATURAS_DIR.glob(f"Data_{ano}-{mes:02d}_*.pdf"))

    logging.info(f"Abrindo conexão SMB com {server} (usuário {user})...")
    try:
        smbclient.register_session(server, username=user, password=senha)
    except Exception as e:
        raise ErroFatal(f"Falha ao conectar no SMB {server}: {e}") from e
    logging.info("Conexão SMB aberta.")

    falhas = []
    try:
        for arquivo in arquivos:
            try:
                with arquivo.open("rb") as origem, smbclient.open_file(f"{raiz}\\{arquivo.name}", mode="wb") as dest:
                    while bloco := origem.read(1024 * 1024):
                        dest.write(bloco)
                logging.info(f"SMB: enviado {arquivo.name}")
            except Exception as e:
                falhas.append(f"{arquivo.name}: {e}")
                logging.error(f"SMB: falha ao enviar {arquivo.name}: {e}")
        logging.info(f"SMB: {len(arquivos) - len(falhas)}/{len(arquivos)} arquivos enviados para {raiz}")

        limpar_smb_antigos(smbclient, raiz, simular=simular_limpeza)
    finally:
        try:
            smbclient.delete_session(server)
            logging.info("Conexão SMB encerrada.")
        except Exception as e:
            logging.warning(f"Conexão SMB não foi encerrada corretamente: {e}")

    if falhas:
        raise ErroFatal(f"{len(falhas)} arquivo(s) não enviados para o SMB: " + " | ".join(falhas))


def limpar_smb_antigos(smbclient, raiz, simular=False):
    """Apaga do compartilhamento os arquivos SMB_LIMPEZA_PADRAO modificados há mais de SMB_RETENCAO_DIAS."""
    if SMB_RETENCAO_DIAS <= 0:
        logging.info("Limpeza do SMB desativada (SMB_RETENCAO_DIAS <= 0).")
        return
    corte = time.time() - SMB_RETENCAO_DIAS * 86400
    antigos = []
    total = 0
    for entrada in smbclient.scandir(raiz):
        if not entrada.is_file():
            continue
        total += 1
        if fnmatch.fnmatch(entrada.name, SMB_LIMPEZA_PADRAO) and entrada.stat().st_mtime < corte:
            antigos.append(entrada)
    acao = "seriam apagados" if simular else "serão apagados"
    logging.info(f"SMB: {total} arquivos na pasta; {len(antigos)} com mais de {SMB_RETENCAO_DIAS} dias {acao} "
                 f"(padrão '{SMB_LIMPEZA_PADRAO}')")
    for entrada in antigos:
        data = datetime.fromtimestamp(entrada.stat().st_mtime).strftime("%d/%m/%Y")
        if simular:
            logging.info(f"SMB [simulação]: apagaria {entrada.name} (modificado em {data})")
            continue
        try:
            smbclient.remove(entrada.path)
            logging.info(f"SMB: apagado {entrada.name} (modificado em {data})")
        except Exception as e:
            logging.error(f"SMB: falha ao apagar {entrada.name}: {e}")


# --------------------------------------------------------------------------- main
def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Download das faturas da Energisa")
    p.add_argument("--mes", type=int, help="mês da fatura (padrão: regra do dia 10)")
    p.add_argument("--ano", type=int, help="ano da fatura")
    p.add_argument("--uc", action="append", help="baixar só esta UC (cdc); pode repetir")
    p.add_argument("--sem-smb", action="store_true", help="não envia nem limpa a pasta de rede")
    p.add_argument("--checar-email", action="store_true",
                   help="só mostra para qual e-mail o código seria enviado (não pede código)")
    p.add_argument("--simular-limpeza", action="store_true",
                   help="lista os arquivos antigos do SMB sem apagar")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    configurar_logs()
    etapa = "inicialização"
    try:
        ano_padrao, mes_padrao = periodo_referencia()
        ano, mes = args.ano or ano_padrao, args.mes or mes_padrao
        logging.info(f"===== Faturas Energisa - período {mes:02d}/{ano} =====")
        automacao = EnergisaAutomacao(DOCUMENTO)

        if args.checar_email:
            etapa = "consulta do e-mail do código"
            automacao.encontrar_unidade_do_email()
            return 0

        etapa = "limpeza local"
        limpar_faturas_locais(ano, mes)

        etapa = "login na Energisa"
        automacao.login()

        etapa = "download das faturas"
        automacao.baixar_todas(ano, mes, filtro_uc=args.uc)

        if ENVIAR_SMB and not args.sem_smb:
            etapa = "envio para a pasta de rede (SMB)"
            sincronizar_smb(ano, mes, simular_limpeza=args.simular_limpeza)
        else:
            logging.info("Envio para o SMB desativado nesta execução.")

        if automacao.erros:
            logging.info(f"U/C que não baixaram a fatura: {list(automacao.erros)}")
            email_uc.UnidadesComErro(automacao.erros)
        else:
            logging.info("Todas as U/Cs foram baixadas.")
        return 0

    except Exception as e:
        logging.exception(f"Execução interrompida na etapa '{etapa}': {e}")
        email_uc.erro_execucao(etapa, e, traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
