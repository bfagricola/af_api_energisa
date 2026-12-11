#!/usr/bin/env python3
"""
deploy_energisa.py

LÃGICA GERAL DO SCRIPT
----------------------
Executa no servidor Linux o robÃ´ "energisa-download-faturas" via Docker.

O container roda UMA vez e termina (--rm o apaga ao final):
  1. faz login na Energisa e baixa as faturas do perÃ­odo;
  2. salva os PDFs em /python_bf/api_energisa/faturas e os logs em .../logs;
  3. envia os PDFs para a pasta de rede (SMB) "faturaenergia".

Por que cada opÃ§Ã£o do docker run:
  --add-host  -> "faturaenergia" sÃ³ existe no /etc/hosts do servidor, e o
                 container nÃ£o herda esse arquivo; aqui informamos o IP.
  --env-file  -> credenciais e configuraÃ§Ãµes (o .env nÃ£o fica na imagem).
  -v ...:z    -> pastas do servidor montadas no container; o ":z" libera
                 o acesso com SELinux ativo (Oracle Linux).

DecisÃµes de implementaÃ§Ã£o:
  - subprocess.run com LISTA de argumentos (sem shell=True): evita problemas
    de aspas/espaÃ§os e injeÃ§Ã£o de comandos.
  - ConfiguraÃ§Ãµes em constantes no topo: para mudar caminho, IP ou tag,
    altere sÃ³ ali.
  - O cÃ³digo de saÃ­da do container Ã© repassado (0 = sucesso, 1 = erro),
    Ãºtil para cron e monitoramento.

Uso:
    python3 deploy_energisa.py
"""

import subprocess
import sys

# ---------------------------------------------------------------------------
# CONFIGURAÃÃES (altere aqui conforme o ambiente)
# ---------------------------------------------------------------------------

# Imagem publicada no Docker Hub
IMAGEM = "hiannyurt/energisa-download-faturas:latest"

# Pasta do projeto no servidor
PASTA_SERVIDOR = "/python_bf/api_energisa"

# Host da pasta de rede (SMB) e seu IP, que vem do /etc/hosts do servidor
HOST_SMB = "faturaenergia:10.194.0.61"


# ---------------------------------------------------------------------------
# FUNÃÃES
# ---------------------------------------------------------------------------

def montar_comando() -> list[str]:
    """
    Monta o comando, equivalente a:

    sudo docker run --rm --add-host faturaenergia:10.194.0.61
        --env-file /python_bf/api_energisa/.env
        -v /python_bf/api_energisa/logs:/app/logs:z
        -v /python_bf/api_energisa/faturas:/app/faturas:z
        hiannyurt/energisa-download-faturas:latest
    """
    return [
        "sudo", "docker", "run",
        "--rm",                                              # apaga o container ao terminar
        "--add-host", HOST_SMB,                              # resolve o nome do SMB
        "--env-file", f"{PASTA_SERVIDOR}/.env",              # variÃ¡veis de ambiente
        "-v", f"{PASTA_SERVIDOR}/logs:/app/logs:z",          # logs no servidor
        "-v", f"{PASTA_SERVIDOR}/faturas:/app/faturas:z",    # PDFs no servidor
        IMAGEM,
    ]


def executar(comando: list[str]) -> int:
    """
    Executa o comando e devolve o cÃ³digo de saÃ­da.

    A saÃ­da do container aparece direto no terminal (nÃ£o Ã© capturada),
    entÃ£o os logs do robÃ´ sÃ£o exibidos em tempo real.
    """
    print(f">>> Executando: {' '.join(comando)}\n")
    try:
        return subprocess.run(comando).returncode
    except FileNotFoundError:
        # "sudo" ou "docker" nÃ£o instalado/no PATH
        print("ERRO: sudo ou docker nÃ£o encontrado no servidor.")
        return 127


def main() -> None:
    """
    Executa o robÃ´.
 
    NÃO usa sys.exit() aqui: quando o Airflow (PythonVirtualenvOperator)
    chama main(), o sys.exit encerraria o processo antes de o Airflow gravar
    o resultado (script.out), gerando FileNotFoundError.
    Em caso de erro, lanÃ§a RuntimeError -> o Airflow marca a task como FAILED.
    """
    codigo = executar(montar_comando())
    if codigo != 0:
        raise RuntimeError(
            f"ExecuÃ§Ã£o terminou com erro (cÃ³digo {codigo}). "
            f"Veja os logs em {PASTA_SERVIDOR}/logs"
        )
    print("\nExecuÃ§Ã£o concluÃ­da com sucesso.")
 

# Garante que main() sÃ³ roda quando o arquivo Ã© executado diretamente
if __name__ == "__main__":
    try:
        main()
    except RuntimeError as erro:
        print(f"\n{erro}")
        sys.exit(1)