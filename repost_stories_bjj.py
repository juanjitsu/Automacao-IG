"""
Reposta, como Story, um post já publicado no feed do @bjj_creative.
Roda 5x por dia (via cron no workflow) — cada execução tenta repostar UM post,
andando do mais recente para o mais antigo: sempre o próximo post mais novo que
ainda não foi tentado, publicado antes do último post já tentado (sucesso ou
falha). O cursor só anda pra trás no tempo e nunca revisita um post já tentado,
seja qual tiver sido o resultado. Quando não sobrar nenhum post mais antigo que
o cursor, a execução não faz nada (sem erro, sem reiniciar do zero).

Mantém o controle em stories_postados_bjj.txt: uma única linha com a data
(timestamp ISO) do último post tentado. O workflow commita esse arquivo de
volta no repositório a cada execução — é assim que o estado sobrevive entre
execuções no GitHub Actions, que não tem disco persistente.

Limitação atual: carrosséis (media_type=CAROUSEL_ALBUM) são ignorados na
rotação, já que reenviar todos os itens de um carrossel como stories separados
exigiria uma lógica própria. Só posts simples (imagem ou vídeo/reel) entram.

Fotos antigas (mais de DIAS_RECENCIA_FOTO dias a partir de agora) são excluídas
da rotação — só vídeos/reels entram sempre, fotos só se forem recentes.

O Instagram NÃO consegue reingerir vídeo a partir da própria media_url que a API
dele devolve (URL assinada do CDN): o container entra em ERROR genérico ou some
antes do publish ("Media Not Found"). Imagem até passa; vídeo não. A prova é o
repost imediato do instagram_auto_post.py, que publica vídeo em Story sem erro
usando um link do Google Drive. Por isso aqui a mídia é baixada e rehospedada
antes de virar Story.

O Drive não serve para esse rehost: a conta de serviço não tem cota própria e só
consegue tornar público/mover arquivos já existentes, não criar novos. Então o
upload vai para um host temporário anônimo (litterbox, com 0x0.st de reserva).
Os links expiram sozinhos; não precisa de limpeza manual.
"""

import os
import time
import datetime
import requests

IG_USER_ID = os.environ["IG_USER_ID_BJJ"]
IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN_BJJ"]
TRACKING_FILE = "stories_postados_bjj.txt"
GRAPH_VERSION = "v21.0"
DIAS_RECENCIA_FOTO = 30  # fotos só entram na rotação se publicadas nos últimos N dias


def carregar_ultimo_tentado():
    """Lê a data (timestamp ISO) do último post tentado. None se ainda não há histórico."""
    if not os.path.exists(TRACKING_FILE):
        return None
    with open(TRACKING_FILE, encoding="utf-8") as f:
        conteudo = f.read().strip()
    if not conteudo:
        return None
    return datetime.datetime.fromisoformat(conteudo)


def registrar_ultimo_tentado(timestamp_iso):
    """Sobrescreve o arquivo de controle com a data do post que acabou de ser tentado."""
    with open(TRACKING_FILE, "w", encoding="utf-8") as f:
        f.write(timestamp_iso + "\n")


def buscar_com_retry(endpoint, params=None, tentativas=3, timeout=60):
    """GET com novas tentativas em caso de instabilidade de rede/timeout da API."""
    ultimo_erro = None
    for tentativa in range(1, tentativas + 1):
        try:
            r = requests.get(endpoint, params=params, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
            ultimo_erro = e
            print(f"  Falha de rede (tentativa {tentativa}/{tentativas}): {e}", flush=True)
            if tentativa < tentativas:
                time.sleep(5)
    raise ultimo_erro


def baixar_temp(media_url, is_video):
    """Baixa a mídia do post para um arquivo local temporário."""
    extensao = "mp4" if is_video else "jpg"
    caminho = f"/tmp/story_temp.{extensao}"
    with requests.get(media_url, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(caminho, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)
    return caminho


def _upload_litterbox(caminho_local):
    nome = os.path.basename(caminho_local)
    with open(caminho_local, "rb") as f:
        r = requests.post(
            "https://litterbox.catbox.moe/resources/internals/api.php",
            data={"reqtype": "fileupload", "time": "1h"},
            files={"fileToUpload": (nome, f)},
            timeout=120,
        )
    r.raise_for_status()
    return r.text.strip()


def _upload_0x0(caminho_local):
    nome = os.path.basename(caminho_local)
    with open(caminho_local, "rb") as f:
        r = requests.post(
            "https://0x0.st",
            files={"file": (nome, f)},
            headers={"User-Agent": "repost-stories-bjj/1.0"},
            timeout=120,
        )
    r.raise_for_status()
    return r.text.strip()


def rehost_temporario(caminho_local):
    """Sobe o arquivo para um host temporário e devolve o link público direto.
    Tenta mais de um host: se o primeiro estiver fora do ar, usa o seguinte."""
    ultimo_erro = None
    for nome_host, upload in (("litterbox", _upload_litterbox), ("0x0.st", _upload_0x0)):
        try:
            link = upload(caminho_local)
            if not link.startswith("http"):
                raise Exception(f"resposta inesperada: {link!r}")
            print(f"  Rehospedado em {nome_host}: {link}", flush=True)
            return link
        except Exception as e:
            ultimo_erro = e
            print(f"  Falha ao subir em {nome_host}: {e}", flush=True)
    raise Exception(f"Nenhum host de rehospedagem funcionou. Último erro: {ultimo_erro}")


def listar_posts_elegiveis():
    """Busca os posts já publicados no feed (imagem ou vídeo/reel, sem carrossel),
    do mais novo para o mais antigo."""
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media"
    params = {
        "fields": "id,media_type,media_product_type,media_url,timestamp",
        "access_token": IG_ACCESS_TOKEN,
        "limit": 100,
    }
    posts = []
    while endpoint:
        dados = buscar_com_retry(endpoint, params=params)
        posts.extend(dados.get("data", []))
        endpoint = dados.get("paging", {}).get("next")
        params = None  # a URL "next" já vem com todos os parâmetros embutidos

    limite_recencia = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=DIAS_RECENCIA_FOTO)

    elegiveis = []
    for p in posts:
        if p.get("media_type") not in ("IMAGE", "VIDEO"):
            continue
        if p.get("media_product_type") not in ("FEED", "REELS"):
            continue
        if not p.get("media_url"):
            continue

        if p["media_type"] == "IMAGE":
            # Fotos só entram na rotação se forem recentes — vídeos entram sempre.
            publicado_em = datetime.datetime.fromisoformat(p["timestamp"])
            if publicado_em < limite_recencia:
                continue

        elegiveis.append(p)

    elegiveis.sort(key=lambda p: p["timestamp"], reverse=True)  # mais novo primeiro
    return elegiveis


def criar_container_story(media_url, is_video):
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media"
    payload = {
        "media_type": "STORIES",
        "access_token": IG_ACCESS_TOKEN,
    }
    if is_video:
        payload["video_url"] = media_url
    else:
        payload["image_url"] = media_url
    r = requests.post(endpoint, data=payload, timeout=30)
    r.raise_for_status()
    return r.json()["id"]


def aguardar_processamento(container_id, timeout=300):
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{container_id}"
    start = time.time()
    while time.time() - start < timeout:
        r = requests.get(
            endpoint,
            params={"fields": "status_code,status", "access_token": IG_ACCESS_TOKEN},
            timeout=30,
        )
        dados = r.json()
        status = dados.get("status_code")
        if status == "FINISHED":
            return True
        if status == "ERROR":
            raise Exception(f"Erro no processamento do story: {dados!r}")
        time.sleep(10)
    raise TimeoutError(f"Timeout esperando processamento do story ({container_id}).")


def publicar(container_id):
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media_publish"
    r = requests.post(
        endpoint,
        data={"creation_id": container_id, "access_token": IG_ACCESS_TOKEN},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def main():
    print("Iniciando busca de posts elegíveis...", flush=True)
    ultimo_tentado = carregar_ultimo_tentado()
    elegiveis = listar_posts_elegiveis()
    print(f"{len(elegiveis)} post(s) elegível(is) encontrado(s) no total.", flush=True)

    if ultimo_tentado is None:
        pendentes = elegiveis
    else:
        pendentes = [
            p for p in elegiveis
            if datetime.datetime.fromisoformat(p["timestamp"]) < ultimo_tentado
        ]

    if not pendentes:
        print("Nenhum post mais antigo que o último tentado. Nada a fazer.", flush=True)
        return

    candidato = pendentes[0]
    is_video = candidato["media_type"] == "VIDEO"
    print(f"Tentando repostar no Story: {candidato['id']} "
          f"(publicado em {candidato['timestamp']})", flush=True)

    sucesso = False
    try:
        print("Baixando mídia do post...", flush=True)
        caminho_local = baixar_temp(candidato["media_url"], is_video)

        print("Rehospedando temporariamente...", flush=True)
        url_publica = rehost_temporario(caminho_local)
        os.remove(caminho_local)

        # Erro "Media Not Found" (subcódigo 2207006) é tratado pela Meta como
        # transitório — a solução recomendada é gerar um novo container e tentar
        # de novo, então fazemos isso automaticamente até MAX_TENTATIVAS vezes
        # antes de desistir e marcar esse post como falho.
        MAX_TENTATIVAS = 3
        for tentativa in range(1, MAX_TENTATIVAS + 1):
            try:
                container_id = criar_container_story(url_publica, is_video)
                print(f"Container criado (tentativa {tentativa}): {container_id}", flush=True)
                aguardar_processamento(container_id)
                publicar(container_id)
                print("Repostado com sucesso.", flush=True)
                sucesso = True
                break
            except requests.exceptions.HTTPError as e:
                print(f"Falhou (HTTP) na tentativa {tentativa}: {e.response.status_code} - {e.response.text}", flush=True)
                if tentativa < MAX_TENTATIVAS:
                    time.sleep(5)
            except Exception as e:
                print(f"Falhou na tentativa {tentativa}: {e}", flush=True)
                if tentativa < MAX_TENTATIVAS:
                    time.sleep(5)

        if not sucesso:
            print(f"Desistindo após {MAX_TENTATIVAS} tentativas.", flush=True)
    except Exception as e:
        print(f"Falhou ao baixar/rehospedar a mídia: {e}", flush=True)

    # Avança o cursor de qualquer forma (sucesso ou falha) — nunca revisita.
    registrar_ultimo_tentado(candidato["timestamp"])


if __name__ == "__main__":
    main()
