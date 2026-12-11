from airflow.decorators import dag, task
from airflow.operators.empty import EmptyOperator
import pendulum
import os
import sys

# --- Caminhos de Configuração ---
os.environ['PATH'] = '/bin:' + os.environ['PATH']
PATH_TO_PYTHON_BINARY = "/python_bf/api_energisa/.venv/bin/python"
# Variável com o caminho do diretório que o script precisa
DIRETORIO_DO_SCRIPT = "/python_bf/api_energisa/" 
# ------------------------------

default_args = {
    'owner': 'HiannyUrt',
    'email': ['hianny.urt@bomfuturo.com.br'],
    'email_on_failure': True,
    "retries": 1,
    "retry_delay": pendulum.duration(seconds=60)
}

@dag(
    dag_id='Download_Faturas_Energia', 
    description= "Automação para Baixar Faturas da Energisa",
    start_date= pendulum.datetime(2024, 1, 1, tz='America/Cuiaba'),
    default_args= default_args,
    schedule= "0 1 2,15,25 * *", 
    max_active_runs= 1,
    dagrun_timeout= 3600,
    catchup= False,
    tags=['Jobs','Rpa', 'Api','Energia']
)
def Automacao_Energisa_Faturas():
    
    inicio = EmptyOperator(task_id="inicio")
    fim = EmptyOperator(task_id="fim")

    @task.external_python(
        task_id="executar_automacao_energisa",
        python=PATH_TO_PYTHON_BINARY
    )
    def call_job_energisa(diretorio_script_path: str):
        
        import sys
        import os # Importamos 'os' para manipulação do sistema de arquivos
        
        # 🚨 CORREÇÃO ESSENCIAL: Muda o Current Working Directory (CWD) 🚨
        # Isso garante que caminhos relativos como 'faturas/' sejam resolvidos
        # a partir de /python_bf/api_energisa/
        try:
            os.chdir(diretorio_script_path)
            # Opcional: Para logar e confirmar o novo diretório de trabalho
            # print(f"CWD alterado para: {os.getcwd()}") 
        except OSError as e:
            # Lançar exceção se não conseguir mudar de diretório
            raise Exception(f"Erro fatal: Não foi possível mudar o diretório de trabalho para {diretorio_script_path}. Detalhe: {e}") 
            
        # Adiciona o caminho ao sys.path para que o 'from download_faturas import iniciar_job' funcione
        sys.path.append(diretorio_script_path) 
        
        # Importa e executa a função principal
        from run_baixar_faturas import main
        main()

    # Passa o caminho do diretório como argumento para a função da task
    task_energisa = call_job_energisa(diretorio_script_path=DIRETORIO_DO_SCRIPT)

    inicio >> task_energisa >> fim
    
Automacao_Energisa_Faturas()