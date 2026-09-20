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

Reaproveitar a media_url que a própria API do Instagram retorna para um post já
publicado, como fonte de um novo Story, falha de forma consistente e genérica
(status ERROR, ou "Media Not Found" ao publicar), independente da idade ou tipo
do post. Por isso, a mídia é baixada e rehospedada no Google Drive (mesma pasta
'ja_postado_bjj' já usada pelo restante da automação) antes de virar Story, e o
arquivo temporário é apagado do Drive logo em seguida, sucesso ou falha.
"""

import os
import time
import datetime
import requests
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from google.oauth2 import service_account

IG_USER_ID = os.environ["IG_USER_ID_BJJ"]
IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN_BJJ"]
GDRIVE_POSTED_FOLDER_ID = os.environ["GDRIVE_POSTED_FOLDER_ID_BJJ"]
SERVICE_ACCOUNT_FILE = "service_account.json"  # gerado a partir do secret no workflow
SCOPES = ["https://www.googleapis.com/auth/drive"]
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


def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds)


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


def rehost_no_drive(drive, caminho_local, is_video):
    """Sobe o arquivo pro Drive, torna público e devolve (file_id, url_publica)."""
    mimetype = "video/mp4" if is_video else "image/jpeg"
    media = MediaFileUpload(caminho_local, mimetype=mimetype, resumable=False)
    arquivo = drive.files().create(
        body={"name": os.path.basename(caminho_local), "parents": [GDRIVE_POSTED_FOLDER_ID]},
        media_body=media,
        fields="id",
    ).execute()
    file_id = arquivo["id"]
    drive.permissions().create(
        fileId=file_id,
        body={"role": "reader", "type": "anyone"},
    ).execute()
    return file_id, f"https://drive.google.com/uc?export=download&id={file_id}"


def deletar_do_drive(drive, file_id):
    """Remove o arquivo temporário do Drive. Nunca deixa uma falha aqui derrubar o script."""
    try:
        drive.files().delete(fileId=file_id).execute()
    except Exception as e:
        print(f"  Aviso: não consegui apagar o arquivo temporário do Drive ({file_id}): {e}", flush=True)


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
        params = None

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
    file_id_drive = None
    drive = None
    try:
        print("Baixando mídia do post...", flush=True)
        caminho_local = baixar_temp(candidato["media_url"], is_video)

        print("Rehospedando no Google Drive...", flush=True)
        drive = get_drive_service()
        file_id_drive, url_publica = rehost_no_drive(drive, caminho_local, is_video)
        os.remove(caminho_local)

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
    finally:
        if file_id_drive and drive:
            deletar_do_drive(drive, file_id_drive)

    # Avança o cursor de qualquer forma (sucesso ou falha) — nunca revisita.
    registrar_ultimo_tentado(candidato["timestamp"])


if __name__ == "__main__":
    main()
