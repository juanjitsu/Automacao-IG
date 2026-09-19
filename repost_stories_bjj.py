"""
Reposta, como Story, um post antigo já publicado no feed do @bjj_creative.
Roda 5x por dia (via cron no workflow) — cada execução escolhe e reposta UM post,
seguindo uma fila rotativa: sempre o mais antigo ainda não repostado. Quando todos
os posts já tiverem sido repostados uma vez, a fila reinicia do começo sozinha.

Mantém o controle em stories_postados_bjj.txt (um ID de mídia por linha), que o
workflow commita de volta no repositório a cada execução — é assim que o estado
sobrevive entre execuções no GitHub Actions, que não tem disco persistente.

Limitação atual: carrosséis (media_type=CAROUSEL_ALBUM) são ignorados na rotação,
já que reenviar todos os itens de um carrossel como stories separados exigiria uma
lógica própria. Só posts simples (imagem ou vídeo/reel) entram no ciclo.

Fotos antigas (mais de DIAS_RECENCIA_FOTO dias) são excluídas da rotação — só
vídeos/reels entram sempre, fotos só se forem recentes.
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


def carregar_ja_repostados():
    if not os.path.exists(TRACKING_FILE):
        return set()
    with open(TRACKING_FILE, encoding="utf-8") as f:
        return {linha.strip() for linha in f if linha.strip()}


def registrar_repostado(media_id):
    with open(TRACKING_FILE, "a", encoding="utf-8") as f:
        f.write(media_id + "\n")


def reiniciar_ciclo():
    """Todos os posts já foram repostados uma vez — limpa o histórico e recomeça."""
    open(TRACKING_FILE, "w", encoding="utf-8").close()


def listar_posts_elegiveis():
    """Busca os posts já publicados no feed (imagem ou vídeo/reel, sem carrossel),
    do mais antigo para o mais novo."""
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media"
    params = {
        "fields": "id,media_type,media_product_type,media_url,timestamp",
        "access_token": IG_ACCESS_TOKEN,
        "limit": 100,
    }
    posts = []
    while endpoint:
        r = requests.get(endpoint, params=params, timeout=30)
        r.raise_for_status()
        dados = r.json()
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
            publicado_em = datetime.datetime.fromisoformat(p["timestamp"])
            if publicado_em < limite_recencia:
                continue

        elegiveis.append(p)

    elegiveis.sort(key=lambda p: p["timestamp"])  # mais antigo primeiro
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
            raise Exception(f"Erro no processamento do story: {dados.get('status')}")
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
    ja_repostados = carregar_ja_repostados()
    elegiveis = listar_posts_elegiveis()
    print(f"{len(elegiveis)} post(s) elegível(is) encontrado(s).", flush=True)

    if not elegiveis:
        print("Nenhum post elegível encontrado na conta (fora carrosséis).", flush=True)
        return

    pendentes = [p for p in elegiveis if p["id"] not in ja_repostados]

    if not pendentes:
        print("Todos os posts já foram repostados nesse ciclo. Reiniciando a fila.", flush=True)
        reiniciar_ciclo()
        pendentes = elegiveis

    for candidato in pendentes:
        is_video = candidato["media_type"] == "VIDEO"
        print(f"Tentando repostar no Story: {candidato['id']} "
              f"(publicado em {candidato['timestamp']})", flush=True)

        try:
            container_id = criar_container_story(candidato["media_url"], is_video)
            aguardar_processamento(container_id)
            publicar(container_id)
        except Exception as e:
            print(f"  Falhou, pulando este post: {e}", flush=True)
            registrar_repostado(candidato["id"])
            continue

        registrar_repostado(candidato["id"])
        print("Repostado com sucesso.", flush=True)
        return

    print("Nenhum post pendente pôde ser repostado nesta execução (todos falharam).", flush=True)


if __name__ == "__main__":
    main()
