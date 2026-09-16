"""
Automação de postagem no Instagram - @turtlesouplab
Fluxo:
1. Lista arquivos na pasta 'fila' do Google Drive (ordenados por prefixo numérico: 01_, 02_...)
2. Pega o arquivo mais antigo da fila
3. Gera legenda com IA (Claude) baseada no nome do arquivo
4. Torna o arquivo publicamente acessível (link direto) no Drive
5. Cria container de mídia no Instagram e publica
6. Se publicado com sucesso, deleta o arquivo do Drive
"""

import os
import time
import requests
from googleapiclient.discovery import build
from google.oauth2 import service_account
import anthropic

# ---------- CONFIG ----------
GDRIVE_FOLDER_ID = os.environ["GDRIVE_FOLDER_ID"]      # ID da pasta 'fila'
GDRIVE_POSTED_FOLDER_ID = os.environ["GDRIVE_POSTED_FOLDER_ID"]  # ID da pasta 'ja_postado'
IG_USER_ID = os.environ["IG_USER_ID"]                   # 38392192207095844
IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN"]
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
SERVICE_ACCOUNT_FILE = "service_account.json"            # gerado a partir do secret no workflow

SCOPES = ["https://www.googleapis.com/auth/drive"]
GRAPH_VERSION = "v21.0"


# ---------- GOOGLE DRIVE ----------
def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds)


def get_next_file(drive):
    """Retorna o arquivo mais antigo da fila (por prefixo numérico 01_, 02_...)."""
    results = drive.files().list(
        q=f"'{GDRIVE_FOLDER_ID}' in parents and trashed = false",
        fields="files(id, name, mimeType)",
        orderBy="name",
    ).execute()
    files = results.get("files", [])
    if not files:
        return None
    return files[0]  # já vem ordenado alfabeticamente = ordem numérica


def make_public(drive, file_id):
    """Torna o arquivo acessível por link público e retorna a URL direta."""
    drive.permissions().create(
        fileId=file_id,
        body={"role": "reader", "type": "anyone"},
    ).execute()
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def move_to_posted(drive, file_id):
    """Move o arquivo da pasta 'fila' para 'ja_postado' (não exige ser dono do arquivo)."""
    drive.files().update(
        fileId=file_id,
        addParents=GDRIVE_POSTED_FOLDER_ID,
        removeParents=GDRIVE_FOLDER_ID,
        fields="id, parents",
    ).execute()


# ---------- LEGENDA COM IA ----------
def gerar_legenda(nome_arquivo):
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    prompt = f"""
    Write a short Instagram caption for a day trading post (futures, ICT methodology).
    File name/context: {nome_arquivo}
    Style: direct, motivational, mention the setup if identifiable from the file name
    (Turtle Soup, FVG, Order Block, Breaker Block, Silver Bullet).
    Write the caption in English.
    Include 5 to 8 relevant trading hashtags at the end.
    Reply with ONLY the final caption, no explanations.
    """
    msg = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    legenda = msg.content[0].text.strip()
    return f"{legenda}\n#turtlesouplab"


# ---------- INSTAGRAM ----------
def criar_container(media_url, caption, is_video):
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media"
    payload = {
        "caption": caption,
        "access_token": IG_ACCESS_TOKEN,
    }
    if is_video:
        payload["media_type"] = "REELS"
        payload["video_url"] = media_url
    else:
        payload["image_url"] = media_url

    r = requests.post(endpoint, data=payload)
    r.raise_for_status()
    return r.json()["id"]


def aguardar_processamento(container_id, timeout=180):
    """Necessário para vídeos - espera o status ficar FINISHED."""
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{container_id}"
    start = time.time()
    while time.time() - start < timeout:
        r = requests.get(
            endpoint,
            params={"fields": "status_code", "access_token": IG_ACCESS_TOKEN},
        )
        status = r.json().get("status_code")
        if status == "FINISHED":
            return True
        if status == "ERROR":
            raise Exception("Erro no processamento do container do Instagram.")
        time.sleep(10)
    raise TimeoutError("Timeout esperando processamento do vídeo.")


def publicar(container_id):
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media_publish"
    r = requests.post(
        endpoint,
        data={"creation_id": container_id, "access_token": IG_ACCESS_TOKEN},
    )
    if r.status_code != 200:
        print(f"Erro ao publicar: {r.text}")
    r.raise_for_status()
    return r.json()


# ---------- FLUXO PRINCIPAL ----------
def main():
    drive = get_drive_service()
    arquivo = get_next_file(drive)

    if not arquivo:
        print("Fila vazia. Nada para postar.")
        return

    nome = arquivo["name"]
    is_video = arquivo["mimeType"].startswith("video/")

    print(f"Processando: {nome} ({'vídeo' if is_video else 'imagem'})")

    url_publica = make_public(drive, arquivo["id"])
    legenda = gerar_legenda(nome)

    container_id = criar_container(url_publica, legenda, is_video)

    aguardar_processamento(container_id)

    resultado = publicar(container_id)
    print(f"Publicado com sucesso: {resultado}")

    move_to_posted(drive, arquivo["id"])
    print(f"Arquivo '{nome}' movido para 'ja_postado'.")


if __name__ == "__main__":
    main()
