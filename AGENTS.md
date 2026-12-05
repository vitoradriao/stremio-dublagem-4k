# AGENTS.md: Dublagem 4K Local

Instruções para qualquer IA ou pessoa que continuar este projeto. Leia também o README.md.

## O que é

Add-on Stremio para o Nuvio Desktop. Para cada filme ou episódio, ele junta o vídeo 2160p de uma fonte TorBox com o áudio PT-BR de uma versão 1080p/720p dublada. Só usa a biblioteca padrão do Python 3.10+, mais FFmpeg e FFprobe portáteis em `%LOCALAPPDATA%\StremioDublagem4K\ffmpeg`.

- `addon.py`: servidor HTTP (porta 7014), cálculo do atraso, EDL do mpv, remux sob demanda, cache de atrasos.
- `sources.py`: busca de fontes no Torrentio/TorBox e nos add-ons do perfil do Nuvio.
- `test_addon.py`: testes (`py -B -m unittest test_addon`, cerca de 40 s).

## Rodar

- Servidor: `pythonw -B addon.py serve` na pasta do projeto. Não inicia sozinho com o Windows.
- Antes de reiniciar, confira se não há `ffmpeg` filho rodando. Depois, `http://127.0.0.1:7014/manifest.json` deve mostrar a versão nova.
- O player do Nuvio Desktop é o libmpv (`C:\Program Files\Nuvio\libmpv-2.dll`, mpv 0.40). Dá para testar fora do Nuvio carregando essa DLL via ctypes.

## Como funciona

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

## Estado (5/dez/2026, versão 0.3.2)

- Medido com mídia real: Carros (`tt0317219`, 4K UHD + WEB-DL open matte, 18,8 s mais longo) deu +13,72 s em 37 s. The Wire T1E2 (`tt0306414:1:2`) deu −20 ms em 15 s. A comparação de imagem falhava no Carros.
- Não há gabarito: as faixas inglês e português do mesmo arquivo dublado divergem em até 0,14 s.
- Antes: a fonte EDL foi validada no Nuvio (salto imediato, preferência de áudio PT respeitada, legendas do 4K mantidas). A sincronia sintética ficou dentro de um quadro. O cache faz o replay ser instantâneo.

## Próximos passos

1. O usuário conferir assistindo se a boca bate com a fala no Carros. Se não bater, comparar os candidatos inglês e português e investigar a liderança e a tolerância.
2. The Wire T1E1 (`tt0306414:1:1`): o nó do TorBox não respondia TCP. Tentar de novo mais tarde.
3. Ideias ainda não feitas: iniciar o servidor junto com o Windows; testar no Stremio Desktop; detectar mudança de atraso no meio do vídeo (cortes diferentes) e avisar.
