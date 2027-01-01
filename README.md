# MigradorDrive

Copia arquivos do **OneDrive pessoal** (ou de uma pasta local) para o **Google Drive** pela internet, em pedaços de 16 MB — os arquivos passam pela memória e **não ocupam disco**. Se fechar o programa ou cair a conexão, ele continua de onde parou (estado em SQLite).

- Windows e Linux (ambiente gráfico; não roda em SSH puro sem X11)
- Nada é apagado na origem; no destino o programa só mexe em arquivos que ele mesmo criou
- Pausa/retoma com segurança; relatório de falhas em CSV; log em arquivo

## Instalação

**Windows** (PowerShell, na pasta do projeto):

```powershell
powershell -ExecutionPolicy Bypass -File .\instalar_windows.ps1
.\Abrir_Migrador.bat
```

**Linux** (Debian/Ubuntu/Mint/Zorin):

```bash
bash instalar_linux.sh
./abrir_migrador.sh
```

Requer Python 3.10+.

## Login nas contas

- **Microsoft/OneDrive:** usa o app público do projeto (device flow: abre `microsoft.com/link` e digita o código). O login precisa ser de conta **pessoal** — OneDrive corporativo não funciona. O Client ID do app já vem fixo no programa; não há nada da Microsoft para configurar na interface.
- **Google Drive:** o escopo pedido é o restrito `drive.file` (só arquivos/pastas criados pelo próprio programa). Opções:
  1. o mantenedor pode embutir o `google_client_secret.json` dele ao lado do `migrador.py` (arquivo do desktop app; **não vai para o git** — está no `.gitignore`), ou
  2. cada usuário usa o próprio: no botão *JSON do Google...* da tela inicial, escolher o JSON baixado do Google Cloud (a janela traz o passo a passo, incluindo o modo Teste/testadores).

  Como o escopo é restrito, a pasta de destino é sempre uma pasta **criada pelo programa** na raiz do seu Drive (ex.: "Migrado do OneDrive") — basta digitar o nome no campo de destino.

  Para **desconectar** (apaga e revoga o acesso salvo; o próximo login pede aprovação de novo no navegador), use o botão vermelho *Desconectar...* ao lado de cada conta.

> Atenção: com o JSON de outro projeto do Google Cloud, o login aparece como "app não verificado" — é o aviso padrão do Google para apps sem verificação. Veja o passo a passo completo em [GUIA.txt](GUIA.txt).

## Onde ficam os dados

Config, tokens de login, banco de estado, relatório e log vão para a pasta de dados do usuário (nada fica na pasta do programa):

- Windows: `%LOCALAPPDATA%\MigradorDrive`
- Linux: `$XDG_DATA_HOME/migrador-drive` (ou `~/.local/share/migrador-drive`)
- macOS: `~/Library/Application Support/MigradorDrive`

A variável de ambiente `MIGRADOR_HOME` sobrescreve esse caminho. Arquivos de versões antigas que viviam ao lado do `migrador.py` são copiados automaticamente na primeira abertura.

Tokens são gravados com permissão restrita (600) no Linux/macOS. **Nunca compartilhe** `ms_token.json`, `google_token.json`, `google_client_secret.json` nem `estado.db` — eles dão acesso direto às suas contas.

## Observações

- Limite de envio do Google Drive: ~750 GB/dia por conta. Se atingir, o programa para sozinho e você continua no dia seguinte.
- Arquivos já migrados (mesmo nome e tamanho no destino) são pulados; se o nome existir com tamanho diferente, o novo arquivo é salvo como `arquivo (2).ext`.
- Datas de modificação originais são preservadas nos arquivos enviados.
- Detalhes internos em [DOCUMENTACAO.md](DOCUMENTACAO.md).

## Licença

MIT — veja [LICENSE](LICENSE).
