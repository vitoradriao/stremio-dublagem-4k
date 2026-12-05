# Dublagem 4K Local

O add-on procura um vídeo 2160p em cache no TorBox e uma versão com áudio em português para o mesmo filme ou episódio. O FFmpeg compara o som e, se preciso, as cenas das duas versões e, ao apertar play, entrega o MKV conforme o Nuvio o lê. O vídeo 4K mantém a codificação original e a dublagem fica como faixa padrão.

## Usar no Nuvio Desktop

Abra o PowerShell na pasta do projeto e inicie o servidor.

~~~powershell
py addon.py serve
~~~

No Nuvio Desktop, abra **Configurações → Mídia → Conteúdo e descoberta → Addons** e adicione **http://127.0.0.1:7014/manifest.json**. Mova **Dublagem 4K Local** para o início dos add-ons para ela ser a primeira aba de fonte, após **Todos**, quando oferecer um resultado.

O add-on usa o Torrentio com TorBox e os demais add-ons HTTPS habilitados no perfil ativo do Nuvio Desktop. Ele procura por áudio em português nos nomes e descrições das fontes. Quando encontra um resultado 2160p identificado como dublado nas fontes consultadas, deixa a opção pronta a cargo do provedor. Scrapers nativos do Nuvio e fontes que exigem cabeçalhos personalizados ficam fora da consulta.

Em **4K · PT-BR · TorBox · permite avançar**, o add-on só calcula o atraso e entrega ao player um roteiro EDL do mpv com os dois links. O vídeo e as legendas vêm do 4K, o áudio vem da versão dublada, e os dois são lidos direto do TorBox. Dá para avançar, voltar e retomar. Funciona no Nuvio Desktop, cujo player é o mpv, e o Nuvio escolhe a faixa dublada pela preferência de idioma de áudio. Quando a dublagem precisa tocar depois do vídeo, o 4K começa esse tanto depois, porque o mpv ignora início negativo no áudio. Em Carros, por exemplo, o 4K começa 13,7 s depois. O atraso começa a ser calculado quando você abre a lista de fontes e fica guardado em **media\atrasos.json**, então tocar de novo ou retomar não espera o cálculo. Se a sincronia de um título ficar errada, apague esse arquivo para recalcular.

Em **4K · PT-BR sob demanda · TorBox**, os dois fluxos são lidos pela rede durante o play, sem gerar um arquivo no disco. A confirmação de sincronia pode atrasar o início por alguns segundos. Com FFmpeg 8.0 ou superior, o MKV informa a duração total logo no início. O modo sob demanda serve um fluxo sequencial. A versão preparada abaixo permite pular para qualquer ponto do episódio.

O projeto usa Python 3.10 ou superior, FFmpeg e FFprobe. No computador em que foi desenvolvido, os binários portáteis já estão em %LOCALAPPDATA%\StremioDublagem4K\ffmpeg. Em outro computador, coloque [FFmpeg e FFprobe](https://ffmpeg.org/download.html) no PATH. O Stremio Desktop aceita o mesmo manifesto, e a descoberta automática lê as fontes do perfil do Nuvio neste PC.

## Na TV (Fire Stick)

O servidor agora escuta na rede local e sobe junto com o Windows pelo atalho **Dublagem 4K Local**. A conta do Nuvio já está com o manifesto pelo IPv4 deste PC:

~~~text
http://192.168.1.2:7014/manifest.json
~~~

Se o IP mudar, troque o endereço na conta do Nuvio; confira o IPv4 atual neste PC. O Fire Stick e o PC precisam estar na mesma rede. O PC tem que ficar ligado e com o servidor rodando.

Na TV, a primeira fonte é **4K · PT-BR · HLS · permite avançar**, que o ExoPlayer lê nativamente. O áudio Português (Brasil) já vem como padrão; o áudio original fica como segunda opção. Dá para pausar, avançar e retomar. O primeiro play leva cerca de 19 s porque o servidor abre os dois fluxos e corta o primeiro segmento; os saltos levam de 11 a 13 s. No PC, a fonte EDL continua vindo primeiro, porque o mpv lê o roteiro sem passar pelo HLS.

O HLS foi medido no Carros 4K com o libmpv deste PC: 19,3 s para iniciar, 13,0 s para saltar para 45 min e 10,8 s para voltar para 10 min, com diferença de áudio e vídeo entre 33 e 42 ms. O Fire Stick ainda não foi testado; se o vídeo engasgar ou o áudio atrasar, registre o modelo da TV e o horário.

## Preparar um episódio

Pegue os dois arquivos do mesmo episódio. Você pode usar arquivos baixados pelo TorBox ou links diretos HTTPS para o vídeo. Para comparação automática, os links precisam permitir que o FFmpeg salte para outras partes do arquivo. Arquivos locais foram usados no teste de reprodução. Com links diretos, o programa lê as fontes pela rede e grava o MKV final antes do play.

~~~powershell
py addon.py preparar --id tt1234567:2:5 --video "D:\Series\S02E05-4K.mkv" --dub "D:\Series\S02E05-dublado.mkv"
~~~

Substitua tt1234567 pelo IMDb da **série** e ajuste a temporada e o episódio no fim do ID. Para um filme, use só o IMDb do filme. Quando terminar, reabra as fontes do item no Nuvio ou no Stremio e selecione **Dublagem 4K Local**.

O MKV vai para a pasta **media** do projeto e ocupa aproximadamente o tamanho do original 4K mais a nova faixa. Para usar outro disco, indique a mesma pasta ao iniciar o servidor e ao preparar o vídeo.

~~~powershell
py addon.py --media-dir "D:\Dublagem4K" serve
py addon.py --media-dir "D:\Dublagem4K" preparar --id tt1234567:2:5 --video "D:\Series\S02E05-4K.mkv" --dub "D:\Series\S02E05-dublado.mkv"
~~~

## Escolher a faixa ou ajustar a sincronia

O comando de listagem ajuda quando a faixa brasileira estiver sem identificação ou houver várias opções em português.

~~~powershell
py addon.py tracks "D:\Series\S02E05-dublado.mkv"
~~~

Acrescente **--audio-track 2** ao comando de preparo, usando o índice exibido. Quando houver só uma faixa identificada como Português sem indicação de país, o add-on entende que ela é a dublagem que você escolheu ao indicar a origem. Verifique se é PT-BR.

O modo automático compara primeiro o áudio. Quando a versão dublada também traz o idioma do 4K, ele compara essas duas faixas. Se não houver, ou se elas não baterem, compara a dublagem com a mixagem original do 4K, que tem as mesmas músicas e efeitos. Ele procura o trecho até 60 s antes ou depois e confere cinco pontos entre 10% e 85% do vídeo. O ajuste só vale se os pontos concordarem em 0,2 s, e a precisão é de 20 ms. Se o áudio não decidir, ele compara cinco janelas de imagem e estima um ajuste de até aproximadamente cinco segundos, em passos de 100 ms. Se os trechos não coincidirem o suficiente ou indicarem mudanças de atraso, ele interrompe o preparo. Para duas versões do mesmo corte com atraso conhecido, use **--offset-ms -600** para adiantar o áudio em 600 ms ou **--offset-ms 350** para atrasá-lo em 350 ms. Diferenças de corte ou velocidade podem exigir sincronização por trecho.

Os testes usaram uma amostra sintética 4K HEVC de 10 bits com sinalização PQ. Conferiram o SHA-256 de cada pacote de vídeo, a correção de 600 ms de atraso, a rejeição de um corte diferente e a leitura do MKV pelo endereço HTTP local, inclusive por intervalos de bytes. O teste real em A Escuta, T1E1, usou vídeo 2160p e áudio do Blu-ray 720p dual áudio, ambos via Torrentio com TorBox. O Nuvio Desktop reproduziu a faixa Português (Brasil). O SHA-256 do vídeo HEVC ficou idêntico. O cliente Stremio Desktop ainda não foi testado neste computador. O alinhamento pelo áudio estimou +13,72 s em Carros, com 4K UHD e dublagem WEB-DL open matte 18,8 s mais longa, que a comparação de imagem rejeitava, e −20 ms em A Escuta T1E2. As faixas em inglês e em português da versão dublada concordaram em 0,2 s nos dois casos. A sincronia de Carros foi conferida assistindo e bateu. O HLS foi testado pelo servidor HTTP e pelo libmpv no Carros 4K: 19,3 s para iniciar, saltos de 13,0 s e 10,8 s, 3 faixas e diferença A/V de 33 a 42 ms. O teste `test_hls_http` monta playlists, init e segmentos sintéticos e confere os tamanhos e o `Content-Length`. O Fire Stick ainda não foi testado.

