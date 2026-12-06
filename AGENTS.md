# AGENTS.md: Dublagem 4K Local

Instruções para qualquer IA ou pessoa que continuar este projeto. Leia também o README.md.

## O que é

Add-on Stremio para o Nuvio Desktop. Para cada filme ou episódio, ele junta o vídeo 2160p de uma fonte TorBox com o áudio PT-BR de uma versão 1080p/720p dublada. Só usa a biblioteca padrão do Python 3.10+, mais FFmpeg e FFprobe portáteis em `%LOCALAPPDATA%\StremioDublagem4K\ffmpeg`.

- `addon.py`: servidor HTTP (porta 7014), cálculo do atraso, EDL do mpv, remux sob demanda, cache de atrasos.
- `hls.py`: HLS com fMP4 para o ExoPlayer da TV, com uma faixa separada para o vídeo 4K, a dublagem e o áudio original.
- `sources.py`: busca de fontes no Torrentio/TorBox e nos add-ons do perfil do Nuvio.
- `test_addon.py`: testes (`py -B -m unittest test_addon`, cerca de 40 s).

## Rodar

- Instalar em outro PC: siga o README, seção **Instalar em outro PC**, na ordem e com as conferências de cada passo. Os itens abaixo descrevem o PC original.

- Servidor: `pythonw -B addon.py serve` na pasta do projeto. Ele já inicia sozinho com o Windows pelo atalho **Dublagem 4K Local** em `shell:startup`.
- O servidor escuta em `0.0.0.0:7014`. No PC, use `http://127.0.0.1:7014/manifest.json` ou o IPv4 da rede, hoje `http://192.168.1.2:7014/manifest.json`; na TV, use o IPv4. O endereço de cada fonte sai do cabeçalho `Host` da requisição, e o PC é reconhecido pelo IP de origem para continuar recebendo o EDL primeiro.
- Antes de reiniciar, confira se não há `ffmpeg` filho rodando. Depois, `http://127.0.0.1:7014/manifest.json` deve mostrar a versão nova.
- O player do Nuvio Desktop é o libmpv (`C:\Program Files\Nuvio\libmpv-2.dll`, mpv 0.40). Dá para testar fora do Nuvio carregando essa DLL via ctypes.

## Como funciona

- Fonte **HLS** (`/hls/<id>/master.m3u8`): para o ExoPlayer da TV. Vídeo, dublagem e áudio original são faixas separadas em fMP4; cada uma tem seu próprio FFmpeg, que começa no segmento pedido. O vídeo corta nos pontos de cue do MKV, que são keyframes, então o segmento é igual mesmo que o processo tenha começado antes. A linha do tempo é compartilhada: T = 0 é o primeiro keyframe do 4K que tem dublagem, e os fragmentos levam T + 10 s no `tfdt`, sempre positivo. O PC monta o plano quando a lista de fontes abre. Cada segmento é enviado inteiro, com `Content-Length`; a primeira reprodução leva cerca de 19 s e os saltos, 11 a 13 s.
- Fonte **permite avançar** (`/edl/<id>.edl`): entrega ao mpv um roteiro EDL com os dois links. Vídeo e legendas vêm do 4K e o áudio da dublada. Dá para pular, voltar e retomar.
- Fonte **sob demanda**: o FFmpeg remonta um MKV contínuo. Não dá para pular.
- Convenção do atraso: `offset_ms = tempo no 4K - tempo na dublada`. Positivo: a dublagem toca depois (o EDL começa o 4K `offset` depois, porque o mpv ignora início negativo). Negativo: a dublada começa `-offset` adiante.
- Ordem do alinhamento (`mux_arguments`):
  1. Áudio (`audio_offset`): envelopes de energia a 50 Hz da mistura e dos graves (<150 Hz) e correlação normalizada. Primeiro busca em ±60 s nos pontos de 30% e 50%, com 20 s de referência e liderança mínima de 0,12 sobre o segundo candidato. Depois refina em 10%, 70% e 85%. Exige 3 pontos ou mais, entre o começo e o fim, concordando em 0,2 s. Pares tentados: o mesmo idioma dos dois lados primeiro, depois a dublagem contra a mixagem original do 4K.
  2. Imagem (`auto_offset`): reserva, com cinco janelas, até cerca de 5 s e passos de 100 ms. Decodifica na GPU (d3d11va) e cai para a CPU se falhar.
- Cache: `media/atrasos.json` (chave sha256 do par de URLs). O cálculo começa quando o usuário abre a lista de fontes. Apague o arquivo para recalcular.

## Regras

- **As URLs das fontes contêm a chave da API do TorBox.** Nunca imprima, registre, commite nem cole essas URLs. Em saídas de teste, troque `https?://\S+` por `[url]`.
- Responda ao usuário em português do Brasil. Ele prefere textos curtos.
- Não use automação de tela (screenshots e cliques): gasta muito. Valide por testes, logs ou libmpv. Para checar algo no Nuvio, peça ao usuário passos curtos.
- Sem dependências novas. Mantenha só a biblioteca padrão.
- Commits em português sem acento, no estilo `feat: ...`, sem trailers. Repositório git só local, sem remoto.
- Diga o que foi medido e o que não foi. Não afirme sincronia que ninguém conferiu assistindo.
- A rede do TorBox oscila muito. Compare tempos na mesma rodada. Às vezes um nó do CDN para de aceitar conexão TCP; isso é a rede, não o código.

## Estado (5/dez/2026, versão 0.4.0)

- Medido com mídia real: Carros (`tt0317219`, 4K UHD + WEB-DL open matte, 18,8 s mais longo) deu +13,72 s em 37 s, e a sincronia foi conferida assistindo. The Wire T1E2 (`tt0306414:1:2`) deu −20 ms em 15 s. A comparação de imagem falhava no Carros.
- HLS medido no Carros com o servidor novo e o libmpv deste PC: início em 19,3 s, salto para 45 min em 13,0 s (+41,6 ms de diferença A/V) e volta para 10 min em 10,8 s (+33,1 ms), com 3 faixas e áudio PT-BR em `aid=1`. O Fire Stick ainda não foi testado.
- O servidor passou a escutar na rede local e o atalho **Dublagem 4K Local** inicia ele com o Windows. A TV precisa abrir o manifesto pelo IPv4 do PC; o PC pode continuar em `127.0.0.1`.
- Não há gabarito exato entre mixagens: as faixas inglês e português do mesmo arquivo dublado divergem em até 0,14 s.
- Antes: a fonte EDL foi validada no Nuvio (salto imediato, preferência de áudio PT respeitada, legendas do 4K mantidas). A sincronia sintética ficou dentro de um quadro. O cache faz o replay ser instantâneo.

## Próximos passos

1. Testar no Fire Stick: a conta do Nuvio já está com o manifesto `http://192.168.1.2:7014/manifest.json`; abrir o app na TV, deixar sincronizar e conferir o HLS, o áudio PT-BR padrão e os saltos. Se o IP do PC mudar, trocar o endereço na conta.
2. The Wire T1E1 (`tt0306414:1:1`): o nó do TorBox não respondia TCP antes. Tentar de novo mais tarde.
3. Ideias ainda não feitas: testar no Stremio Desktop; detectar mudança de atraso no meio do vídeo (cortes diferentes) e avisar.
