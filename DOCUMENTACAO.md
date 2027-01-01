# Migrador OneDrive -> Google Drive: como funciona

Programa pessoal, com janela, que copia arquivos do OneDrive pessoal para o Google Drive pela internet, sem guardar os arquivos no disco. Funciona no Windows e no Linux. Todo o código está em um único arquivo: `migrador.py`.

## 1. Visão geral

O programa lê os arquivos do OneDrive pela API da Microsoft (Microsoft Graph) e envia ao Google Drive pela API do Google, em pedaços de 16 MB. Os dados passam pela memória do computador e não são gravados em disco.

Etapas de uma migração, na ordem:

1. **Login.** Você entra nas duas contas. Os logins ficam salvos em arquivos e valem nas próximas aberturas.
2. **Escolha das pastas.** O botão "Carregar pastas do OneDrive" lista as pastas da raiz. A escolha é guardada em `config.json` (campo `selected`).
3. **Varredura.** O programa lê todas as subpastas e arquivos escolhidos e grava a lista no banco `estado.db`. Pastas já varridas não são lidas de novo, a menos que a opção "Reler as pastas" esteja marcada.
4. **Criação de pastas.** Cria no Google Drive toda a árvore de pastas, 8 por vez.
5. **Envio dos arquivos.** Um grupo de "workers" (o número do campo "Envios ao mesmo tempo") pega arquivos da fila. Cada worker baixa um pedaço do OneDrive e envia ao Google, em loop, até terminar o arquivo.
6. **Relatório.** No fim, grava `relatorio_falhas.csv` com o que falhou ou foi ignorado.

Pausar ou fechar a janela é seguro. Ao abrir de novo, o programa continua de onde parou. Arquivos já enviados não são enviados de novo.

## 2. Arquivos da pasta

| Arquivo | Para que serve |
|---|---|
| `migrador.py` | Todo o programa (janela e lógica). |
| `config.json` | Configurações: ID do app Microsoft, pasta de destino, envios simultâneos, pastas escolhidas. |
| `google_client_secret.json` | Chave do app Google (baixada no Google Cloud). **Sensível.** |
| `google_token.json` | Login salvo do Google. **Sensível.** |
| `ms_token.json` | Login salvo da Microsoft. **Sensível.** |
| `estado.db` | Banco SQLite com a lista de arquivos e o andamento. |
| `relatorio_falhas.csv` | Gerado ao final ou pelo botão "Abrir relatório de falhas". |
| `requirements.txt` | Bibliotecas Python necessárias. |
| `instalar_linux.sh` | Instala tudo no Linux. |
| `abrir_migrador.sh` / `Abrir_Migrador.bat` | Abrem o programa no Linux / no Windows. |
| `GUIA.txt` | Passo a passo do cadastro das chaves Microsoft e Google. |

Os dados (config, tokens, `estado.db`, relatório e log) ficam na pasta de dados do usuário (`DATA_DIR` em `migrador.py`: `%LOCALAPPDATA%\MigradorDrive` no Windows, `~/.local/share/migrador-drive` no Linux; `MIGRADOR_HOME` sobrescreve). Arquivos de versões antigas ao lado do `migrador.py` são copiados para lá automaticamente na primeira abertura. Nunca compartilhe os tokens nem o `estado.db`.

## 3. Usar no Linux

Testado pelo autor no Windows. O Linux tem instalador próprio (`instalar_linux.sh`) e o código cuida das diferenças (suspensão via `systemd-inhibit`, `xdg-open`), mas ainda não foi exercitado ponta a ponta numa instalação Linux limpa — trate como experimental até alguém testar.

### Instalação (Debian, Ubuntu, Mint, Zorin)

1. Copie a pasta `MigradorDrive` inteira para o Linux, por exemplo para `~/MigradorDrive`.
2. Abra um terminal na pasta e rode:

```
bash instalar_linux.sh
```

Isso instala `python3`, `python3-tk` (necessário para a janela), `python3-venv`, `xdg-utils` e cria um ambiente isolado `.venv` com as bibliotecas.

3. Para abrir:

```
./abrir_migrador.sh
```

### Continuar a migração que começou no Windows

Copie junto estes arquivos: `config.json`, `google_client_secret.json`, `google_token.json`, `ms_token.json` e `estado.db`. Os logins e o estado funcionam nos dois sistemas. Se o login falhar no Linux, é só clicar em "Entrar no ..." de novo.

Para não mandar tudo de novo, feche o programa no Windows antes de copiar, e não rode os dois ao mesmo tempo.

### Particularidades do Linux

- Precisa de ambiente gráfico (área de trabalho). Não abre por SSH puro. Por SSH com X11, use `ssh -X`.
- O login do Google abre o navegador e recebe a resposta em um endereço local. O navegador precisa estar na mesma máquina do programa.
- O login da Microsoft usa um código: o programa mostra no registro e abre `microsoft.com/link`. Funciona em qualquer navegador, até em outro aparelho.
- Para o computador não dormir durante a migração, o programa usa `systemd-inhibit`. Sem ele (sistemas sem systemd), desligue a suspensão manualmente nas configurações de energia.
- O botão "Abrir relatório de falhas" usa `xdg-open`.
- Caracteres especiais nos nomes de arquivo não são problema: os nomes vêm da API, não do disco.

## 4. Como o código é organizado

Tudo em `migrador.py`, de cima para baixo:

| Parte | O que faz |
|---|---|
| Constantes do topo | Caminhos dos arquivos, endereços das APIs, permissões (`MS_SCOPES`, `G_SCOPES`), tamanho do pedaço (`CHUNK`). |
| `keep_awake`, `open_file` | Pontos que mudam entre Windows e Linux (evitar suspensão, abrir arquivo). |
| `class DB` | Acesso ao `estado.db` (SQLite), protegido por trava para uso por várias linhas de execução. |
| `class MS` | Login e chamadas da Microsoft. |
| `class G` | Login e chamadas do Google, com tentativa de novo automática. |
| `class Engine` | O motor: varredura, criação de pastas, download, upload, workers. |
| `class App` | A janela (Tkinter): botões, lista de pastas, barra de progresso, registro. |

### Login Microsoft (`class MS`)
- Usa a biblioteca `msal` em modo "cliente público" contra a autoridade `consumers` (só contas pessoais).
- O login usa o fluxo por código (`initiate_device_flow`), que dispensa endereço de retorno.
- O token fica em `ms_token.json` e é renovado sozinho.
- `get()` repete a chamada se a Microsoft pedir para esperar (429) ou falhar (5xx).

### Login Google (`class G`)
- Usa `google-auth-oauthlib` com o arquivo `google_client_secret.json`.
- Permissão: `https://www.googleapis.com/auth/drive` (acesso total, necessário para ver pastas que já existem). Se mudar essa constante, apague `google_token.json` e entre de novo.
- `req()` renova o token, repete em caso de erro temporário e para o programa (`Fatal`) quando o Drive está cheio ou o limite diário acabou.

### Motor (`class Engine`)
- `scan` / `_scan_tree`: lê o OneDrive por `/me/drive/items/{id}/children` e grava cada item na tabela `items`. Itens do tipo "package" (OneNote) são marcados como `skipped`.
- `ensure_folder` / `_ensure`: cria uma pasta no Google ou reaproveita uma existente de mesmo nome. O mapa caminho -> id fica na tabela `folders`.
- `fresh_url`: pede ao OneDrive o link de download do arquivo. **Atenção:** a chamada não pode usar `$select`, porque a Microsoft então omite o link.
- `fetch`: baixa um pedaço (`Range`) do arquivo. Se o link vencer, pede outro.
- `_upload`: abre uma sessão de envio "retomável" no Google e manda pedaço por pedaço. Se um pedaço falhar, consulta quanto o Google já recebeu e continua dali. No fim confere que o tamanho no destino é igual ao da origem.
- `transfer`: antes de enviar, procura no destino um arquivo de mesmo nome e tamanho. Se achar, considera feito (é o que evita duplicar ao reiniciar).
- `worker`: laço de cada envio simultâneo. Pega o próximo arquivo da fila assim que termina o anterior. Erros de um arquivo são gravados e o laço segue para o próximo.
- `run`: coordena tudo e é chamado pelo botão Iniciar.

### Estado (`estado.db`)
- `items(id, path, kind, size, od_id, status, msg)`: `kind` é `file` ou `dir`. `status` é `pending`, `done`, `error` ou `skipped`. `od_id` é o id do item no OneDrive.
- `folders(path, gid)`: caminho relativo -> id da pasta no Google.
- `meta(k, v)`: guarda a lista de pastas já varridas (`scanned`).

Para ver o estado no terminal:

```
sqlite3 estado.db "select status, count(*), round(sum(size)/1073741824.0,1) from items where kind='file' group by status;"
```

## 5. Alterações comuns

| Quero... | Onde mexer |
|---|---|
| Mudar o tamanho do pedaço | `CHUNK` no topo. Precisa ser múltiplo de 256 KiB. Mais memória por envio quando maior. |
| Mudar o limite de envios simultâneos | `Spinbox` em `App.build` (`to=8`) e `max(1, min(8, ...))` em `App.start`. |
| Mudar quantas pastas criar ao mesmo tempo | `ThreadPoolExecutor(8)` em `Engine.run`. |
| Mudar o nome da pasta de destino padrão | `"Migrado do OneDrive"` em `App.build` e `App.start`. |
| Refazer os arquivos com erro | Botão "Tentar de novo os que falharam" (ou, no banco: `update items set status='pending' where status='error';`). |
| Recomeçar do zero | Feche o programa e apague `estado.db`. Nada é apagado no OneDrive nem no Google. |
| Trocar de conta Google | Apague `google_token.json` e entre de novo. |
| Trocar de conta Microsoft | Apague `ms_token.json` e entre de novo. |
| Reler uma pasta para achar arquivos novos | Marque "Reler as pastas do OneDrive" antes de Iniciar. |

## 6. Limites e cuidados

- O Google limita o envio a cerca de 750 GB por dia por conta. Ao atingir, o programa para e mostra a mensagem. Continue no dia seguinte.
- Se o Drive de destino ficar sem espaço, o programa também para com mensagem clara.
- O programa só **lê** o OneDrive e nunca apaga nada lá nem no Google.
- Dois programas abertos ao mesmo tempo na mesma pasta duplicam o trabalho. Mantenha uma cópia aberta.
- Se o app do Google estiver em modo "Teste", o login expira a cada 7 dias. Publique o app na tela de consentimento OAuth para evitar.
- Os três arquivos `*_token.json` e `google_client_secret.json` dão acesso às contas. Não envie nem compartilhe.
- Arquivos do OneNote não são copiados e aparecem no relatório.

## 7. Problemas conhecidos e soluções

| Sintoma | Causa e solução |
|---|---|
| "Arquivo sem link de download" | A chamada de `fresh_url` estava usando `$select`. Já corrigido. Se voltar, confira se não foi reintroduzido. |
| Erro `redirect_uri` no login Microsoft | O app na Azure não tem o endereço `http://localhost` cadastrado. Já contornado pelo login por código. É preciso "Permitir fluxos de cliente público = Sim" na Azure. |
| "login salvo expirou" ao abrir | Clique em "Entrar no ..." da conta indicada. |
| Janela não abre no Linux | Falta `python3-tk` ou está sem ambiente gráfico. Rode `bash instalar_linux.sh`. |
| Tela parecia mostrar poucos envios | Versões antigas listavam só arquivos depois do primeiro pedaço. Já corrigido na versão atual. |
| Pasta de destino não aparece na lista | O Google só mostra pastas com a permissão `drive` completa. Entre de novo no Google. |

## 8. Criar as chaves de novo

Veja `GUIA.txt`. Resumo: um app na Azure (conta pessoal, "Permitir fluxos de cliente público = Sim") para o ID da Microsoft, e um projeto no Google Cloud com a Google Drive API ativada e um cliente OAuth do tipo "App para computador" para o JSON do Google.
