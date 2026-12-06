# Dublagem 4K Local

Add-on para o Nuvio que junta o vídeo 4K de uma fonte do TorBox com o áudio em português de uma versão dublada em 1080p ou 720p do mesmo filme ou episódio. Ele roda num PC com Windows. Procura as duas versões nos add-ons que o Nuvio desse PC já usa, calcula o atraso entre elas e entrega ao player uma fonte com o vídeo 4K original e a dublagem como áudio padrão. Nada é recodificado.

O PC precisa estar ligado e com o servidor rodando enquanto alguém assiste, no próprio PC ou na TV.

## Fontes que aparecem no Nuvio

Quando encontra uma combinação, o add-on mostra estas fontes com o nome **Dublagem 4K Local**:

| Fonte | Para que serve | Avançar e voltar |
|---|---|---|
| **4K · PT-BR · TorBox · permite avançar** | Nuvio Desktop, cujo player é o mpv. O player lê o 4K e a dublagem direto do TorBox, seguindo um roteiro EDL. | Sim |
| **4K · PT-BR · HLS · permite avançar** | Nuvio na TV (Fire Stick ou Android TV, player ExoPlayer). O PC busca os dois arquivos e entrega em segmentos. | Sim |
| **4K · PT-BR sob demanda · TorBox** | Reserva. O FFmpeg do PC monta um MKV contínuo. | Não |
| **4K · PT-BR · arquivo preparado** | Só aparece para títulos gerados com o comando `preparar`. | Sim |

No PC, a fonte EDL vem primeiro. Na TV, vem a HLS. O add-on identifica a TV pelo IP de origem. Se o 4K encontrado já tem áudio em português, o add-on não mostra nada e deixa a fonte original.

## Instalar em outro PC

Passo a passo para configurar do zero num Windows 10 ou 11. Os comandos são para o PowerShell. Cada passo termina com uma conferência; só siga quando ela der certo.

### O que a pessoa precisa ter

- PC com Windows 10 ou 11 na mesma rede da TV. Cabo de rede é melhor, porque um remux 4K costuma passar de 50 Mb/s.
- Assinatura do TorBox. O vídeo 4K só é usado se estiver em cache no TorBox.
- Conta do Nuvio, com o Nuvio Desktop instalado no PC. Para a TV, o app do Nuvio na TV com a mesma conta.

### 1. Instalar Python, FFmpeg e Git

~~~powershell
winget install -e --id Python.Python.3.14
winget install -e --id Gyan.FFmpeg
winget install -e --id Git.Git
~~~

Feche e abra o PowerShell para carregar o novo PATH. Confira:

~~~powershell
py --version
ffmpeg -version
ffprobe -version
~~~

O Python precisa ser 3.11 ou superior, e o FFmpeg, 8.0 ou superior. No PC original, o servidor rodou com Python 3.11 e 3.14 e com o FFmpeg 9.1 da gyan.dev. Se não puder colocar o FFmpeg no PATH, copie `ffmpeg.exe` e `ffprobe.exe` para `%LOCALAPPDATA%\StremioDublagem4K\ffmpeg`. O add-on procura primeiro no PATH e depois nessa pasta.

### 2. Baixar o projeto

~~~powershell
$pasta = "$env:USERPROFILE\stremio-dublagem-4k"
git clone https://github.com/vitoradriao/stremio-dublagem-4k.git $pasta
~~~

O repositório é privado. O dono precisa adicionar a conta do GitHub da pessoa como colaboradora antes do `git clone`. Sem acesso ao GitHub, copie a pasta do projeto para `$pasta`, sem a subpasta `media`. Os comandos seguintes usam `$pasta`; defina a variável de novo se abrir outro PowerShell.

Confira: `Test-Path "$pasta\addon.py"` deve responder `True`.

### 3. Configurar as fontes no Nuvio Desktop

O add-on não tem lista própria de fontes. Ele consulta os add-ons HTTPS ativos no perfil em uso do Nuvio Desktop deste PC, que ficam em `%APPDATA%\Nuvio`.

1. Abra [torrentio.strem.fun/configure](https://torrentio.strem.fun/configure), escolha o TorBox como serviço de debrid, cole a chave da API do TorBox da pessoa e copie o link de instalação.
2. No Nuvio Desktop, abra **Configurações → Mídia → Conteúdo e descoberta → Addons** e adicione esse link.
3. Opcional: adicione outros add-ons que listem versões dubladas com link direto de debrid. Fontes sem link HTTPS direto, como torrents sem debrid, são ignoradas.

O 4K precisa aparecer em cache no TorBox (o Torrentio marca com `[TB+]`). A versão dublada precisa ser 1080p ou 720p e ter no nome ou na descrição algo como "dublado", "dual", "PT-BR" ou 🇧🇷.

Confira se o add-on enxerga as fontes. O comando mostra só os domínios, sem as chaves:

~~~powershell
cd $pasta
py -B -c "import os, pathlib, sources; from urllib.parse import urlsplit; print(sorted({urlsplit(u).hostname for u in sources.configured_sources(pathlib.Path(os.environ['APPDATA'], 'Nuvio'))}))"
~~~

A lista deve incluir `torrentio.strem.fun`. Se vier vazia, abra e feche o Nuvio Desktop e confira se o add-on foi adicionado no perfil em uso.

### 4. Testar o servidor

~~~powershell
cd $pasta
py -B addon.py serve
~~~

Ele mostra dois endereços: **No PC**, com `127.0.0.1`, e **Na TV (mesma rede)**, com o IPv4 do PC. Anote o segundo. Em outro PowerShell, confira:

~~~powershell
Invoke-RestMethod http://127.0.0.1:7014/manifest.json | Select-Object name, version
(Invoke-RestMethod http://127.0.0.1:7014/stream/movie/tt0317219.json).streams | Select-Object description
~~~

O segundo comando procura Carros (`tt0317219`) e deve listar as fontes da tabela acima. O resultado depende do que o TorBox e os add-ons da pessoa encontram; se vier vazio, tente outro filme popular com versão dublada. Pare o servidor com Ctrl+C antes do passo 6.

### 5. Liberar a rede para a TV

Só é preciso para assistir na TV. Num PowerShell aberto como administrador:

~~~powershell
New-NetFirewallRule -DisplayName "Dublagem 4K Local" -Direction Inbound -Protocol TCP -LocalPort 7014 -Action Allow -Profile Private
Get-NetConnectionProfile
~~~

Se a rede aparecer como `Public`, troque para privada, usando o nome mostrado em `InterfaceAlias`:

~~~powershell
Set-NetConnectionProfile -InterfaceAlias "Ethernet" -NetworkCategory Private
~~~

No roteador, reserve o IPv4 do PC (reserva de DHCP). O endereço do add-on leva esse IP; se ele mudar, PC e TV perdem o add-on até você trocar o endereço no Nuvio.

No PC original, o firewall do Windows estava desligado, então este passo não foi exercitado lá.

### 6. Iniciar junto com o Windows

O atalho abaixo fica na pasta de inicialização do Windows e roda o servidor sem janela:

~~~powershell
$pasta = "$env:USERPROFILE\stremio-dublagem-4k"
$pythonw = (py -c "import sys; print(sys.executable)").Replace("python.exe", "pythonw.exe")
$atalho = (New-Object -ComObject WScript.Shell).CreateShortcut("$([Environment]::GetFolderPath('Startup'))\Dublagem 4K Local.lnk")
$atalho.TargetPath = $pythonw
$atalho.Arguments = "-B `"$pasta\addon.py`" serve"
$atalho.WorkingDirectory = $pasta
$atalho.WindowStyle = 7
$atalho.Save()
Start-Process "$([Environment]::GetFolderPath('Startup'))\Dublagem 4K Local.lnk"
~~~

Confira com `Invoke-RestMethod http://127.0.0.1:7014/manifest.json`. Só pode haver um servidor por vez na porta 7014. Se o teste do passo 4 ainda estiver aberto, o atalho não sobe.

### 7. Adicionar o add-on no Nuvio

Use o endereço **Na TV** do passo 4, para PC e TV usarem o mesmo:

~~~text
http://IPv4-DO-PC:7014/manifest.json
~~~

No Nuvio Desktop, abra **Configurações → Mídia → Conteúdo e descoberta → Addons**, adicione o endereço e mova **Dublagem 4K Local** para o início. Assim ele vira a primeira aba de fonte depois de **Todos**. Se a pessoa só assiste no PC, `http://127.0.0.1:7014/manifest.json` também serve.

Os add-ons ficam na conta do Nuvio. Abra o Nuvio na TV com a mesma conta, espere sincronizar e confira se **Dublagem 4K Local** aparece. Se não aparecer, adicione o mesmo endereço no app da TV.

### 8. Conferir assistindo

- **No PC:** abra um filme, escolha **4K · PT-BR · TorBox · permite avançar** e confira se o áudio está em português e se a boca bate com a fala. O primeiro play espera o cálculo do atraso: no PC original, 15 s num episódio de The Wire e 37 s em Carros. Depois, o atraso fica guardado e o play começa direto. O Nuvio escolhe a faixa pelo idioma de áudio preferido; se vier em inglês, troque a faixa no player ou ajuste essa preferência.
- **Na TV:** escolha **4K · PT-BR · HLS · permite avançar**. No PC original, pelo mesmo caminho, o início levou cerca de 19 s e cada salto de 11 a 13 s. O Fire Stick ainda não foi testado.

## Atualizar

~~~powershell
cd "$env:USERPROFILE\stremio-dublagem-4k"
git pull
Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" | Where-Object CommandLine -match 'addon\.py.*serve' | ForEach-Object { Stop-Process -Id $_.ProcessId }
Start-Process "$([Environment]::GetFolderPath('Startup'))\Dublagem 4K Local.lnk"
~~~

Não reinicie com alguém assistindo: o play cai.

## Segurança

- O link do Torrentio contém a chave do TorBox. Não compartilhe esse link nem cole em conversas, issues ou capturas de tela.
- O servidor não tem senha. Qualquer aparelho da mesma rede consegue usá-lo, e a fonte EDL entrega os links do TorBox com a chave. Use só na rede de casa e nunca encaminhe a porta 7014 no roteador.
- O add-on não guarda chaves. Ele lê as fontes do perfil do Nuvio a cada consulta, então cada pessoa usa a própria conta do TorBox.

## Problemas comuns

| Sintoma | O que fazer |
|---|---|
| `ffmpeg não encontrado` | Instale pelo passo 1 e reabra o PowerShell. Com o atalho, reinicie o servidor (seção Atualizar) ou o PC. |
| Nenhuma fonte **Dublagem 4K Local** no título | O 4K não está em cache no TorBox, não há versão dublada com link direto ou o 4K já tem áudio em português. Refaça a conferência do passo 3. |
| Erro "Nenhuma faixa disponível pôde ser sincronizada" | O cálculo do atraso falhou em todas as combinações. Tente a outra fonte ou prepare o título com `--offset-ms`. |
| A TV não abre o add-on ou a fonte | Confira a mesma rede, o passo 5 e se o IPv4 do PC mudou. Teste no PC: `Invoke-RestMethod http://IPv4-DO-PC:7014/manifest.json`. |
| Sincronia errada num título | Apague `media\atrasos.json` e reinicie o servidor; o atraso é recalculado. |
| O servidor não sobe | Outra instância já usa a porta: `Get-NetTCPConnection -LocalPort 7014 -State Listen`. |

## Como o atraso é calculado

Primeiro pelo áudio. Quando a versão dublada também traz o idioma do 4K, ele compara essas duas faixas. Se não houver, ou se elas não baterem, compara a dublagem com a mixagem original do 4K, que tem as mesmas músicas e efeitos. Ele procura o trecho até 60 s antes ou depois e confere cinco pontos entre 10% e 85% do vídeo. O ajuste só vale se os pontos concordarem em 0,2 s, e a precisão é de 20 ms.

Se o áudio não decidir, ele compara cinco janelas de imagem e estima um ajuste de até cerca de 5 s, em passos de 100 ms. A imagem é decodificada pela GPU quando possível e pela CPU como reserva. Se os trechos não coincidirem ou indicarem mudanças de atraso no meio do vídeo, a combinação é descartada.

O cálculo começa quando a lista de fontes é aberta e o resultado fica em `media\atrasos.json`, então tocar de novo ou retomar não espera. Quando a dublagem precisa tocar depois do vídeo, a fonte EDL começa o 4K esse tanto depois, porque o mpv ignora início negativo no áudio. Em Carros, por exemplo, o 4K começa 13,7 s depois.

## Preparar um título em disco

Útil para arquivos locais ou quando o automático falha. O comando gera um MKV com o vídeo 4K original e a dublagem, que aparece como **4K · PT-BR · arquivo preparado**.

~~~powershell
py addon.py preparar --id tt1234567:2:5 --video "D:\Series\S02E05-4K.mkv" --dub "D:\Series\S02E05-dublado.mkv"
~~~

Use o IMDb da **série** com temporada e episódio no fim do ID, ou só o IMDb para um filme. `--video` e `--dub` aceitam arquivos locais ou links diretos HTTPS que permitam saltos. O MKV vai para a pasta `media` e ocupa cerca do tamanho do 4K mais a nova faixa. Para usar outro disco, passe a mesma pasta ao servidor e ao preparo:

~~~powershell
py addon.py --media-dir "D:\Dublagem4K" serve
py addon.py --media-dir "D:\Dublagem4K" preparar --id tt1234567:2:5 --video "D:\Series\S02E05-4K.mkv" --dub "D:\Series\S02E05-dublado.mkv"
~~~

Para escolher a faixa quando a brasileira está sem identificação ou há várias em português, liste os índices e acrescente `--audio-track` com o índice exibido:

~~~powershell
py addon.py tracks "D:\Series\S02E05-dublado.mkv"
~~~

Quando há só uma faixa marcada como português sem país, o add-on assume que é a dublagem. Confira se é PT-BR. Com atraso conhecido, use `--offset-ms -600` para adiantar o áudio em 600 ms ou `--offset-ms 350` para atrasá-lo em 350 ms. Cortes ou velocidades diferentes podem exigir sincronização por trecho, que o add-on não faz.

## Testes e o que foi medido

~~~powershell
py -B -m unittest test_addon
~~~

A suíte leva cerca de 40 s. Ela cobre o remux com uma amostra sintética 4K HEVC de 10 bits com PQ (SHA-256 de cada pacote de vídeo, 600 ms de atraso, rejeição de corte diferente, leitura por intervalos de bytes), a rota EDL e o cache de atrasos, o alinhamento por áudio com 13,7 s de diferença, o retorno da GPU para a CPU e as playlists, init e segmentos HLS.

Com mídia real, no PC original:

- A Escuta T1E1: vídeo 2160p com áudio do Blu-ray 720p, os dois via Torrentio com TorBox. O Nuvio Desktop tocou a faixa PT-BR e o vídeo HEVC saiu bit a bit igual.
- Carros: 4K UHD com dublagem WEB-DL open matte 18,8 s mais longa, que a comparação de imagem rejeitava. O áudio estimou +13,72 s, e a sincronia foi conferida assistindo.
- A Escuta T1E2: −20 ms. As faixas inglês e português da versão dublada concordaram em 0,2 s.
- HLS no Carros 4K, pelo libmpv do PC: 19,3 s para iniciar, saltos de 13,0 s e 10,8 s, diferença de áudio e vídeo de 33 a 42 ms.

Ainda não testados: Fire Stick, Stremio Desktop e qualquer PC além do original.

Notas de desenvolvimento, estado atual e regras para agentes estão em [AGENTS.md](AGENTS.md).
