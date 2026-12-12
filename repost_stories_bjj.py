"""
Reposta, como Story, um conteúdo já publicado no feed do @bjj_creative.
Roda 5x por dia (via cron no workflow) — cada execução reposta UM post, andando
do mais recente para o mais antigo. O cursor só anda pra trás no tempo e nunca
revisita um post já tentado, seja qual tiver sido o resultado. Quando não sobrar
nada mais antigo que o cursor, a execução não faz nada (sem erro, sem reiniciar).

DE ONDE VEM A MÍDIA: da pasta 'ja_postado_bjj' do Google Drive, não da API do
Instagram. O Instagram não consegue reingerir vídeo a partir da media_url que a
própria API dele devolve (URL assinada do CDN): o container entra em ERROR
genérico ou some antes do publish ("Media Not Found"). Rehospedar em host público
também não serve — a service account do Drive não tem cota para criar arquivos
novos, e os hosts anônimos (transfer.sh, litterbox, 0x0.st) bloqueiam IP de
datacenter. Mas os arquivos originais de todo post publicado pela automação já
estão no Drive, são do dono da conta, e a service account consegue torná-los
públicos — que é exatamente a fonte de link que o repost imediato do
instagram_auto_post.py usa e que funciona com vídeo sem erro nenhum.

Cada post ocupa vários arquivos no Drive, agrupados pelo post_id no nome
({NN}_{post_id}__{indice}__{uploader}.{ext}). Se for carrossel, reposta só o
primeiro item — mesmo comportamento do repost imediato. Thumbnails ('.thumb.')
e arquivos '.description' são ignorados.

A data usada para ordenar é o modifiedTime do Drive, que o move_to_posted() do
script principal força para o instante da publicação.

Mantém o controle em stories_postados_bjj.txt: uma única linha com o
modifiedTime do último post tentado. O workflow commita esse arquivo de volta no
repositório a cada execução — é assim que o estado sobrevive entre execuções no
GitHub Actions, que não tem disco persistente.

Fotos antigas (mais de DIAS_RECENCIA_FOTO dias) são excluídas da rotação — só
vídeos/reels entram sempre, fotos só se forem recentes.
"""

import os
import re
import time
import datetime
import requests
from googleapiclient.discovery import build
from google.oauth2 import service_account

IG_USER_ID = os.environ["IG_USER_ID_BJJ"]
IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN_BJJ"]
GDRIVE_POSTED_FOLDER_ID = os.environ["GDRIVE_POSTED_FOLDER_ID_BJJ"]
SERVICE_ACCOUNT_FILE = "service_account.json"  # gerado a partir do secret no workflow
SCOPES = ["https://www.googleapis.com/auth/drive"]
TRACKING_FILE = "stories_postados_bjj.txt"
GRAPH_VERSION = "v21.0"
DIAS_RECENCIA_FOTO = 30  # fotos só entram na rotação se publicadas nos últimos N dias

# ---------- RITMO ----------
# O cron do GitHub Actions é "melhor esforço": execuções agendadas são puladas
# em silêncio, e minuto redondo (:00 e :30) é o pior horário possível. Com 22
# crons fixos nesses minutos, boa parte nunca rodava. Agora o workflow roda a
# cada 30 minutos e é AQUI que se decide postar ou não, contando os stories
# ativos pela API. Execução pulada deixa de doer: a próxima compensa.
META_STORIES_DIA = int(os.environ.get("META_STORIES_DIA", "22"))
HORA_INICIO = int(os.environ.get("HORA_INICIO_UTC", "10"))   # 02:00 Los Angeles
HORA_FIM = int(os.environ.get("HORA_FIM_UTC", "2"))          # 18:00 Los Angeles
INTERVALO_MIN = int(os.environ.get("INTERVALO_MIN", "35"))
# Clicar em "Run workflow" e decisao deliberada: posta sem discutir.
FORCAR = os.environ.get("FORCAR_POST", "").lower() in ("1", "true", "yes")


def horas_da_janela():
    if HORA_INICIO <= HORA_FIM:
        return list(range(HORA_INICIO, HORA_FIM + 1))
    return list(range(HORA_INICIO, 24)) + list(range(0, HORA_FIM + 1))


def stories_ativos():
    """Stories das últimas 24h, do mais novo pro mais antigo.

    O endpoint /stories só devolve os que ainda estão no ar, que é exatamente
    a janela de 24h que nos interessa — não precisa de arquivo de estado.
    """
    url = (f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/stories"
           f"?fields=timestamp&access_token={IG_ACCESS_TOKEN}")
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    saida = []
    for item in r.json().get("data", []):
        t = item.get("timestamp")
        if t:
            try:
                saida.append(datetime.datetime.fromisoformat(t))
            except ValueError:
                pass
    return sorted(saida, reverse=True)


def deve_postar():
    """(bool, motivo). Na dúvida, posta: ficar parado é o pior erro."""
    agora = datetime.datetime.now(datetime.timezone.utc)

    if FORCAR:
        return True, "execução manual: postando sem checar horário nem limite"

    if agora.hour not in horas_da_janela():
        return False, (f"fora da janela ({HORA_INICIO}h-{HORA_FIM}h UTC); "
                       f"agora são {agora.hour}h UTC")

    try:
        ativos = stories_ativos()
    except Exception as e:
        print(f"AVISO: não consegui consultar os stories ativos ({e}). "
              "Seguindo para não ficar parado.", flush=True)
        return True, "sem dados do histórico"

    if ativos:
        desde = (agora - ativos[0]).total_seconds() / 60
        if desde < INTERVALO_MIN:
            return False, (f"o último story saiu há {desde:.0f} min; "
                           f"o intervalo mínimo é {INTERVALO_MIN} min")

    if len(ativos) >= META_STORIES_DIA:
        return False, (f"já há {len(ativos)} stories no ar "
                       f"(meta: {META_STORIES_DIA}/dia)")

    return True, f"{len(ativos)} story(s) no ar de uma meta de {META_STORIES_DIA}"


# ---------- ESTADO ----------
def carregar_ultimo_tentado():
    """Lê a data do último post tentado. None se ainda não há histórico."""
    if not os.path.exists(TRACKING_FILE):
        return None
    with open(TRACKING_FILE, encoding="utf-8") as f:
        conteudo = f.read().strip()
    if not conteudo:
        return None
    return parse_data(conteudo)


def registrar_ultimo_tentado(data_iso):
    """Sobrescreve o arquivo de controle com a data do post que acabou de ser tentado."""
    with open(TRACKING_FILE, "w", encoding="utf-8") as f:
        f.write(data_iso + "\n")


def parse_data(texto):
    """Converte o timestamp do Drive (termina em Z) num datetime com timezone."""
    return datetime.datetime.fromisoformat(texto.strip().replace("Z", "+00:00"))


# ---------- GOOGLE DRIVE ----------
def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds)


def make_public(drive, file_id):
    """Torna o arquivo acessível por link público e retorna a URL direta.
    Se já estiver público, o Drive aceita a chamada sem quebrar."""
    try:
        drive.permissions().create(
            fileId=file_id,
            body={"role": "reader", "type": "anyone"},
        ).execute()
    except Exception as e:
        print(f"  Aviso ao tornar público (provavelmente já era): {e}", flush=True)
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def indice_no_carrossel(arquivo):
    """Índice do item dentro do carrossel, a partir do nome
    ({NN}_{post_id}__{indice}__{uploader}.{ext}). Ordenação por texto colocaria
    o item 10 antes do item 2."""
    m = re.match(r"^\d+_.*?__(\d+)__", arquivo["name"])
    if m:
        return (0, int(m.group(1)), "")
    return (1, 0, arquivo["name"])


def listar_posts_postados(drive):
    """Lista os posts já publicados que estão na pasta 'ja_postado_bjj',
    agrupados por post_id, do mais recente para o mais antigo.

    Devolve uma lista de dicts: {"post_id", "item", "modified"}, onde "item" é o
    arquivo a repostar (o primeiro do carrossel, se for carrossel)."""
    files = []
    page_token = None
    while True:
        results = drive.files().list(
            q=f"'{GDRIVE_POSTED_FOLDER_ID}' in parents and trashed = false",
            fields="nextPageToken, files(id, name, mimeType, modifiedTime)",
            orderBy="modifiedTime desc",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        files.extend(results.get("files", []))
        page_token = results.get("nextPageToken")
        if not page_token:
            break

    limite_recencia = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        days=DIAS_RECENCIA_FOTO
    )

    grupos = {}
    for f in files:
        nome = f["name"]
        if nome.endswith(".description"):
            continue
        if ".thumb." in nome:
            continue

        mime = f.get("mimeType", "")
        if not (mime.startswith("video/") or mime.startswith("image/")):
            continue

        m = re.match(r"^\d+_(.*?)__", nome)
        if not m:
            continue  # ignora arquivos fora do padrão de nomeação
        post_id = m.group(1)

        # Fotos só entram na rotação se forem recentes — vídeos entram sempre.
        if mime.startswith("image/") and parse_data(f["modifiedTime"]) < limite_recencia:
            continue

        grupos.setdefault(post_id, []).append(f)

    posts = []
    for post_id, arquivos in grupos.items():
        arquivos.sort(key=indice_no_carrossel)
        posts.append({
            "post_id": post_id,
            "item": arquivos[0],                       # primeiro item do carrossel
            "modified": arquivos[0]["modifiedTime"],
        })

    posts.sort(key=lambda p: parse_data(p["modified"]), reverse=True)  # mais novo primeiro
    return posts


# ---------- INSTAGRAM ----------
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
    r = requests.post(endpoint, data=payload, timeout=60)
    r.raise_for_status()
    return r.json()["id"]


def aguardar_processamento(container_id, timeout=600):
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{container_id}"
    start = time.time()
    while time.time() - start < timeout:
        r = requests.get(
            endpoint,
            params={"fields": "status_code,status", "access_token": IG_ACCESS_TOKEN},
            timeout=60,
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
        timeout=60,
    )
    r.raise_for_status()
    return r.json()


# ---------- PRINCIPAL ----------
def main():
    pode, motivo = deve_postar()
    print(f"Ritmo: {motivo}", flush=True)
    if not pode:
        print("Nada a fazer nesta execução.", flush=True)
        return False

    print("Listando posts já publicados no Drive...", flush=True)
    drive = get_drive_service()
    posts = listar_posts_postados(drive)
    print(f"{len(posts)} post(s) disponível(is) para repost.", flush=True)

    if not posts:
        print("Pasta 'ja_postado_bjj' vazia ou sem arquivos no padrão esperado.", flush=True)
        return

    ultimo_tentado = carregar_ultimo_tentado()
    if ultimo_tentado is None:
        pendentes = posts
    else:
        pendentes = [p for p in posts if parse_data(p["modified"]) < ultimo_tentado]

    if not pendentes:
        print("Nenhum post mais antigo que o último tentado. Nada a fazer.", flush=True)
        return

    candidato = pendentes[0]
    item = candidato["item"]
    is_video = item["mimeType"].startswith("video/")
    print(f"Repostando no Story: {item['name']} (publicado em {candidato['modified']})", flush=True)

    url_publica = make_public(drive, item["id"])
    print(f"Link: {url_publica}", flush=True)

    # Erro "Media Not Found" (subcódigo 2207006) é tratado pela Meta como
    # transitório — a solução recomendada é gerar um novo container e tentar de
    # novo, então fazemos isso até MAX_TENTATIVAS vezes antes de desistir.
    MAX_TENTATIVAS = 3
    sucesso = False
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
            print(f"Falhou (HTTP) na tentativa {tentativa}: "
                  f"{e.response.status_code} - {e.response.text}", flush=True)
            if tentativa < MAX_TENTATIVAS:
                time.sleep(5)
        except Exception as e:
            print(f"Falhou na tentativa {tentativa}: {e}", flush=True)
            if tentativa < MAX_TENTATIVAS:
                time.sleep(5)

    if not sucesso:
        print(f"Desistindo após {MAX_TENTATIVAS} tentativas.", flush=True)

    # Avança o cursor de qualquer forma (sucesso ou falha) — nunca revisita.
    registrar_ultimo_tentado(candidato["modified"])
    return True


if __name__ == "__main__":
    # O GitHub dispara cada vez menos agendamentos quanto mais crons o workflow
    # tem: com 34 nao disparou nenhum. Entao sao 6 crons e cada execucao posta
    # ate MAX_POR_EXECUCAO stories, com pausa entre eles. Quem decide quantos
    # continua sendo o deve_postar.
    MAX_POR_EXECUCAO = int(os.environ.get("MAX_POR_EXECUCAO", "4"))
    PAUSA_ENTRE_POSTS = int(os.environ.get("PAUSA_ENTRE_POSTS", "120"))

    for n in range(MAX_POR_EXECUCAO):
        if n:
            print(f"\nPausa de {PAUSA_ENTRE_POSTS}s antes do próximo story "
                  f"({n + 1} de {MAX_POR_EXECUCAO}).", flush=True)
            time.sleep(PAUSA_ENTRE_POSTS)
        if not main():
            break
