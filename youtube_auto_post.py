"""
Automacao de postagem no YouTube (Shorts) a partir da mesma fila do Drive.

COMO ESCOLHE O QUE POSTAR
-------------------------
Le a pasta 'ja_postados_bjj' — ou seja, so sobe pro YouTube o que JA foi pro
Instagram. Isso evita duas automacoes brigando pelo mesmo arquivo e garante
que o video ja passou pelo preparar_posts_bjj.py (marca d'agua + clipe final).

Dentro de cada grupo (mesmo prefixo numerico) pega o PRIMEIRO item. Se for
video, sobe; se for foto, pula o grupo — Shorts exige video. Pegar o primeiro
tambem evita subir sozinho o clipe de "LIKE & FOLLOW", que e sempre o ultimo
item do carrossel.

COMO LEMBRA O QUE JA SUBIU
--------------------------
Grava uma propriedade no proprio arquivo do Drive (appProperties.yt = id do
video). Sem arquivo de estado, sem commit no repo: se o arquivo tem a
propriedade, ja foi. Uma consulta ao Drive ja filtra por isso.

VARIAVEIS DE AMBIENTE
---------------------
GDRIVE_POSTED_FOLDER_ID   id da pasta ja_postados_bjj
YT_CLIENT_ID              OAuth client id (Google Cloud)
YT_CLIENT_SECRET          OAuth client secret
YT_REFRESH_TOKEN          refresh token gerado uma vez pelo obter_refresh_token_youtube.py
YT_PRIVACY                opcional: public (padrao) | unlisted | private
YT_TAGS                   opcional: tags separadas por virgula
"""

import os
import re
import io
import sys
import datetime

from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload, MediaIoBaseDownload
from googleapiclient.errors import HttpError
from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request

# ---------- CONFIG ----------
GDRIVE_POSTED_FOLDER_ID = os.environ["GDRIVE_POSTED_FOLDER_ID"]
# Fila de onde o Instagram tira os posts. Usada so quando ja_postados nao tem nada novo.
GDRIVE_FILA_FOLDER_ID = os.environ.get("GDRIVE_FILA_FOLDER_ID", "")
YT_CLIENT_ID = os.environ["YT_CLIENT_ID"]
YT_CLIENT_SECRET = os.environ["YT_CLIENT_SECRET"]
YT_REFRESH_TOKEN = os.environ["YT_REFRESH_TOKEN"]
YT_PRIVACY = os.environ.get("YT_PRIVACY", "public")
YT_TAGS = [t.strip() for t in os.environ.get(
    "YT_TAGS", "jiujitsu,bjj,grappling,martialarts,shorts").split(",") if t.strip()]

SERVICE_ACCOUNT_FILE = "service_account.json"
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

# Categoria 17 = Sports. Ver youtube.videoCategories.list se quiser trocar.
CATEGORIA = "17"
MARCA_JA_SUBIU = "yt"
LEGENDA_PADRAO = "Ossss \U0001F44A"
CREDITO = "Credito ao criador original: @{perfil}"
RODAPE = "#Shorts #jiujitsu #bjj #grappling"

# O YouTube corta titulo em 100 caracteres e descricao em 5000.
LIMITE_TITULO = 100
LIMITE_DESCRICAO = 4800

EXT_VIDEO = (".mp4", ".mov", ".webm")


# ---------- DRIVE ----------
def get_drive():
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=DRIVE_SCOPES)
    return build("drive", "v3", credentials=creds)


def extrair_perfil(nome):
    base = nome
    if base.endswith(".description"):
        base = base[: -len(".description")]
    else:
        base = os.path.splitext(base)[0]
        if base.endswith(".thumb"):
            base = base[: -len(".thumb")]
    partes = base.split("__")
    return partes[-1] if len(partes) >= 2 else "desconhecido"


def indice(nome):
    """Mesma ordenacao do instagram_auto_post.py: item numerado vem antes de
    item do yt-dlp (que tem o media_id no lugar do indice)."""
    m = re.match(r"^\d+_.*?__(\d+)__", nome)
    return (0, int(m.group(1)), "") if m else (1, 0, nome)


def eh_video(f):
    return (f.get("mimeType", "").startswith("video/")
            or f["name"].lower().endswith(EXT_VIDEO))


def eh_thumb(nome):
    return ".thumb." in nome or nome.endswith(".description")


def listar(drive, folder_id):
    arquivos, token = [], None
    while True:
        r = drive.files().list(
            q=f"'{folder_id}' in parents and trashed = false",
            fields="nextPageToken, files(id, name, mimeType, size, appProperties, modifiedTime)",
            orderBy="name", pageSize=1000, pageToken=token,
        ).execute()
        arquivos.extend(r.get("files", []))
        token = r.get("nextPageToken")
        if not token:
            return arquivos


def proximo_grupo(drive, folder_id):
    """Primeiro grupo cujo primeiro item e video e ainda nao foi pro YouTube."""
    arquivos = listar(drive, folder_id)
    grupos = {}
    for f in arquivos:
        m = re.match(r"^(\d+)_", f["name"])
        if m:
            grupos.setdefault(m.group(1), []).append(f)

    # Prefixo >= 90000 = prioridade (IBJJF): sobe primeiro.
    for prefixo in sorted(grupos, key=lambda p: (0 if int(p) >= 90000 else 1, int(p))):
        itens = grupos[prefixo]
        midias = sorted([f for f in itens if not eh_thumb(f["name"])],
                        key=lambda f: indice(f["name"]))
        if not midias:
            continue
        marca = (midias[0].get("appProperties") or {}).get(MARCA_JA_SUBIU)
        if marca:
            if marca.startswith("enviando-"):
                print(f"AVISO: grupo {prefixo} esta reservado desde {marca[9:]} e "
                      f"nunca terminou de subir. Confira no canal se ele existe: "
                      f"se nao existir, apague a propriedade 'yt' do arquivo no "
                      f"Drive para devolve-lo a fila.")
            continue

        # So video unico vai pro YouTube. Carrossel fica de fora: o Short sairia
        # com um pedaco solto do post, sem o clipe final (que la e um item
        # separado) e sem o resto do contexto.
        if len(midias) > 1:
            marcar(drive, midias[0]["id"], "carrossel-ignorado")
            continue

        escolhido = midias[0]
        if not eh_video(escolhido):
            marcar(drive, escolhido["id"], "sem-video")
            continue

        desc = next((f for f in itens if f["name"].endswith(".description")), None)
        # A marca vai SEMPRE no primeiro item do grupo (a ancora), nunca no
        # video escolhido: sao o mesmo arquivo so quando o grupo comeca com
        # video, e e a ancora que a consulta acima verifica.
        return {"prefixo": prefixo, "video": escolhido,
                "ancora": midias[0], "desc": desc}
    return None


def baixar(drive, file_id, destino):
    with open(destino, "wb") as fh:
        baixador = MediaIoBaseDownload(fh, drive.files().get_media(fileId=file_id),
                                       chunksize=8 * 1024 * 1024)
        pronto = False
        while not pronto:
            status, pronto = baixador.next_chunk()
            if status:
                print(f"  baixando do Drive: {int(status.progress() * 100)}%")


def marcar(drive, file_id, valor):
    """Grava no arquivo do Drive que ele ja foi tratado. Nao impede o resto do
    fluxo se falhar — mas avisa, porque sem isso o mesmo video sobe de novo."""
    try:
        drive.files().update(fileId=file_id,
                             body={"appProperties": {MARCA_JA_SUBIU: valor}},
                             fields="id, appProperties").execute()
        return True
    except HttpError as e:
        print(f"AVISO: nao consegui marcar o arquivo no Drive: {e}")
        return False


# ---------- YOUTUBE ----------
def get_youtube():
    creds = Credentials(
        token=None,
        refresh_token=YT_REFRESH_TOKEN,
        client_id=YT_CLIENT_ID,
        client_secret=YT_CLIENT_SECRET,
        token_uri="https://oauth2.googleapis.com/token",
        scopes=YT_SCOPES,
    )
    creds.refresh(Request())
    return build("youtube", "v3", credentials=creds)


def montar_textos(nome_arquivo, legenda_original):
    perfil = extrair_perfil(nome_arquivo)
    legenda = (legenda_original or "").strip()

    if legenda:
        primeira = next((l.strip() for l in legenda.splitlines() if l.strip()), "")
    else:
        primeira = ""
    titulo = primeira or LEGENDA_PADRAO
    # Hashtag no titulo conta pro limite e polui; tira.
    titulo = re.sub(r"#\S+", "", titulo).strip(" -|·•")
    if not titulo:
        titulo = LEGENDA_PADRAO
    if len(titulo) > LIMITE_TITULO - 9:
        titulo = titulo[: LIMITE_TITULO - 12].rstrip() + "..."
    titulo = f"{titulo} #Shorts"

    partes = []
    if legenda:
        partes.append(legenda)
    partes.append(CREDITO.format(perfil=perfil))
    partes.append(RODAPE)
    descricao = "\n\n".join(partes)[:LIMITE_DESCRICAO]
    return titulo, descricao


def subir(youtube, caminho, titulo, descricao):
    with open(caminho, "rb") as fh:
        dados = io.BytesIO(fh.read())
    media = MediaIoBaseUpload(dados, mimetype="video/*", chunksize=8 * 1024 * 1024,
                              resumable=True)
    req = youtube.videos().insert(
        part="snippet,status",
        body={
            "snippet": {
                "title": titulo,
                "description": descricao,
                "tags": YT_TAGS,
                "categoryId": CATEGORIA,
            },
            "status": {
                "privacyStatus": YT_PRIVACY,
                "selfDeclaredMadeForKids": False,
            },
        },
        media_body=media,
    )
    resposta = None
    while resposta is None:
        status, resposta = req.next_chunk()
        if status:
            print(f"  enviando pro YouTube: {int(status.progress() * 100)}%")
    return resposta


# ---------- MAIN ----------
def main():
    drive = get_drive()
    # 1) ja_postados: o que ja foi pro Instagram (ordem normal).
    grupo = proximo_grupo(drive, GDRIVE_POSTED_FOLDER_ID)
    origem = "ja_postados"
    # 2) Se nao sobrou nada la, pega da fila. Nao move o arquivo: quando o
    #    Instagram postar, ele move sozinho pra ja_postados, e a marca "yt"
    #    (no proprio arquivo) impede que o YouTube suba de novo.
    if not grupo and GDRIVE_FILA_FOLDER_ID:
        grupo = proximo_grupo(drive, GDRIVE_FILA_FOLDER_ID)
        origem = "fila"
    if not grupo:
        print("Nada novo para subir no YouTube (ja_postados e fila vazias).")
        return
    print(f"Origem: {origem}")

    video = grupo["video"]
    nome = video["name"]
    tamanho = int(video.get("size") or 0)
    print(f"Grupo {grupo['prefixo']}: {nome} ({tamanho / 1e6:.1f} MB)")

    legenda_original = None
    if grupo["desc"]:
        bruto = drive.files().get_media(fileId=grupo["desc"]["id"]).execute()
        legenda_original = bruto.decode("utf-8", errors="ignore")

    titulo, descricao = montar_textos(nome, legenda_original)
    print(f"  titulo: {titulo}")

    local = "video_para_youtube" + os.path.splitext(nome)[1].lower()
    baixar(drive, video["id"], local)

    # Marca ANTES de subir. Marcar depois abre uma janela em que o video ja
    # esta no YouTube mas o Drive ainda nao sabe: se o runner morre ou o Drive
    # recusa a escrita nesse intervalo, a proxima execucao sobe o mesmo video
    # outra vez. Entre publicar duas vezes e nao publicar, o erro barato e nao
    # publicar — entao a marca vem primeiro.
    reserva = f"enviando-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}"
    if not marcar(drive, grupo["ancora"]["id"], reserva):
        print("Nao consegui reservar o arquivo no Drive antes de subir. "
              "Parando aqui para nao arriscar publicar em duplicidade.")
        os.remove(local)
        return 1

    try:
        youtube = get_youtube()
        resultado = subir(youtube, local, titulo, descricao)
    except Exception:
        # O upload falhou: devolve o arquivo para a fila, senao ele ficaria
        # reservado para sempre e nunca subiria.
        marcar(drive, grupo["ancora"]["id"], None)
        raise
    finally:
        if os.path.exists(local):
            os.remove(local)

    vid = resultado.get("id")
    print(f"Publicado: https://youtube.com/shorts/{vid}")

    if not marcar(drive, grupo["ancora"]["id"], vid or "ok"):
        print(f"AVISO: o video subiu, mas nao consegui trocar a reserva pelo id. "
              f"O arquivo continua marcado como '{reserva}', entao NAO vai subir "
              f"de novo — so o id da publicacao e que ficou faltando.")


if __name__ == "__main__":
    try:
        main()
    except HttpError as e:
        # A mensagem crua da API diz o motivo real (cota estourada, escopo
        # errado, canal sem permissao de upload). Sem isso vira adivinhacao.
        print("ERRO da API do Google:", file=sys.stderr)
        print(getattr(e, "content", b"").decode("utf-8", errors="replace") or str(e),
              file=sys.stderr)
        raise
