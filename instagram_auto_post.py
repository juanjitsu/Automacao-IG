"""
Automação de postagem no Instagram (multi-conta, via variáveis de ambiente)
Fluxo:
1. Lista arquivos na pasta 'fila' do Google Drive, agrupados pelo prefixo numérico
   (01_, 02_...) — todos os arquivos com o mesmo prefixo pertencem ao mesmo post.
2. Dentro de um grupo, separa: conteúdo real (será postado), thumbnails (nunca
   postadas, reconhecidas pelo marcador '.thumb.' no nome) e .description (legenda
   original, se existir).
3. Se o grupo tiver 1 arquivo de conteúdo -> post simples (imagem ou Reel).
   Se tiver 2+ arquivos de conteúdo -> carrossel (containers filhos + container pai).
4. Gera legenda com IA (Claude), publica, e arquiva tudo do grupo em 'ja_postado'.
"""

import os
import re
import random
import time
import datetime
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

# Permite reaproveitar este mesmo script para outras contas/nichos sem duplicar código.
# Se não forem definidos, mantém o comportamento original (conta de trading).
IG_HASHTAG = os.environ.get("IG_HASHTAG", "turtlesouplab")
CAPTION_TOPIC = os.environ.get(
    "CAPTION_TOPIC",
    "a day trading post (futures, ICT methodology). Mention the setup if "
    "identifiable from the file name (Turtle Soup, FVG, Order Block, "
    "Breaker Block, Silver Bullet).",
)

# Se "true", além do post no feed, republica automaticamente o mesmo conteúdo
# (primeiro item, se for carrossel) nos Stories da mesma conta.
REPOST_TO_STORY_ON_PUBLISH = os.environ.get("REPOST_TO_STORY_ON_PUBLISH", "false").lower() == "true"

SCOPES = ["https://www.googleapis.com/auth/drive"]
GRAPH_VERSION = "v21.0"


# ---------- GOOGLE DRIVE ----------
def get_drive_service():
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=SCOPES
    )
    return build("drive", "v3", credentials=creds)


def extrair_perfil(nome_arquivo):
    """
    Extrai o nome do perfil/uploader a partir do nome do arquivo. Tanto o padrão
    do yt-dlp ({post_id}__{media_id}__{uploader}) quanto o do gallery-dl
    ({shortcode}__{num}__{username}) colocam o perfil como último segmento antes
    da extensão — então isso funciona para os dois casos.
    """
    base = nome_arquivo
    if base.endswith(".description"):
        base = base[: -len(".description")]
    else:
        base = os.path.splitext(base)[0]
        if base.endswith(".thumb"):
            base = base[: -len(".thumb")]
    partes = base.split("__")
    return partes[-1] if len(partes) >= 2 else "desconhecido"


def obter_ultimo_perfil_postado(drive):
    """Consulta a pasta 'ja_postado' e retorna o perfil do arquivo mais recente,
    pra evitar postar dois posts seguidos do mesmo perfil. Retorna None se a
    pasta estiver vazia (primeira publicação)."""
    results = drive.files().list(
        q=f"'{GDRIVE_POSTED_FOLDER_ID}' in parents and trashed = false",
        fields="files(name, modifiedTime)",
        orderBy="modifiedTime desc",
        pageSize=10,
    ).execute()
    for f in results.get("files", []):
        if f["name"].endswith(".description"):
            continue
        return extrair_perfil(f["name"])
    return None


def indice_no_carrossel(arquivo):
    """
    Extrai o índice do item dentro do carrossel a partir do nome
    ({NN}_{post_id}__{indice}__{uploader}.{ext}) para ordenar numericamente.
    Ordenação por texto colocaria o item 10 antes do item 2.
    Se não conseguir extrair, cai de volta para o nome do arquivo.
    """
    m = re.match(r"^\d+_.*?__(\d+)__", arquivo["name"])
    if m:
        return (0, int(m.group(1)), "")
    return (1, 0, arquivo["name"])


def get_next_group(drive):
    """
    Retorna o próximo grupo de arquivos da fila: todos os arquivos que compartilham
    o mesmo prefixo numérico (NN_) pertencem ao mesmo post. Classifica cada arquivo em:
    - conteudo: será postado (imagem ou vídeo real)
    - thumbs: nunca postada, reconhecida pelo marcador '.thumb.' no nome
    - desc: arquivo .description com a legenda original, se existir
    Retorna None se a fila estiver vazia.
    """
    files = []
    page_token = None
    while True:
        results = drive.files().list(
            q=f"'{GDRIVE_FOLDER_ID}' in parents and trashed = false",
            fields="nextPageToken, files(id, name, mimeType)",
            orderBy="name",
            pageSize=1000,
            pageToken=page_token,
        ).execute()
        files.extend(results.get("files", []))
        page_token = results.get("nextPageToken")
        if not page_token:
            break
    if not files:
        return None

    grupos = {}
    for f in files:
        m = re.match(r"^(\d+)_", f["name"])
        if not m:
            continue  # ignora arquivos fora do padrão de nomeação
        prefixo = m.group(1)
        grupos.setdefault(prefixo, []).append(f)

    # Descarta do sorteio grupos sem nenhuma mídia (ex: só .description). Antes,
    # sortear um desses fazia a execução terminar com "Fila vazia" à toa.
    def tem_midia(arquivos):
        return any(
            not a["name"].endswith(".description")
            and ".thumb." not in a["name"]
            and a["mimeType"].startswith(("image/", "video/"))
            for a in arquivos
        )
    grupos = {p: arqs for p, arqs in grupos.items() if tem_midia(arqs)}

    if not grupos:
        return None

    ultimo_perfil = obter_ultimo_perfil_postado(drive)

    # Perfil de cada grupo = perfil do primeiro arquivo dele (todos os itens de
    # um mesmo post são sempre do mesmo perfil).
    perfil_por_grupo = {
        prefixo: extrair_perfil(arquivos[0]["name"])
        for prefixo, arquivos in grupos.items()
    }

    candidatos = [p for p in grupos if perfil_por_grupo[p] != ultimo_perfil]
    if not candidatos:
        # Só sobrou o mesmo perfil do último post (ou é a primeira publicação) —
        # sem alternativa, usa todos os grupos mesmo.
        candidatos = list(grupos.keys())

    prefixo_escolhido = random.choice(candidatos)
    arquivos_grupo = grupos[prefixo_escolhido]

    conteudo, thumbs, desc = [], [], None
    for f in arquivos_grupo:
        nome = f["name"]
        if nome.endswith(".description"):
            desc = f
        elif ".thumb." in nome:
            thumbs.append(f)
        elif f["mimeType"].startswith(("image/", "video/")):
            conteudo.append(f)

    conteudo.sort(key=indice_no_carrossel)  # ordem correta dentro do carrossel

    # --- Compatibilidade com a nomeação antiga ---
    # Antes do marcador '.thumb.', a thumbnail tinha exatamente o mesmo nome base do
    # vídeo (ex: 04_perfil_ABC.mp4 + 04_perfil_ABC.jpg). Sem este tratamento, esses
    # pares antigos seriam contados como 2 itens e viravam um "carrossel" falso.
    bases_de_video = {
        os.path.splitext(f["name"])[0]
        for f in conteudo
        if f["mimeType"].startswith("video/")
    }
    if bases_de_video:
        conteudo_real, thumbs_legadas = [], []
        for f in conteudo:
            eh_imagem = f["mimeType"].startswith("image/")
            base = os.path.splitext(f["name"])[0]
            if eh_imagem and base in bases_de_video:
                thumbs_legadas.append(f)
            else:
                conteudo_real.append(f)
        if thumbs_legadas:
            print(f"  ({len(thumbs_legadas)} thumbnail(s) na nomeação antiga "
                  f"reconhecida(s) e ignorada(s) como conteúdo)")
        conteudo = conteudo_real
        thumbs.extend(thumbs_legadas)

    return {
        "prefixo": prefixo_escolhido,
        "conteudo": conteudo,
        "thumbs": thumbs,
        "desc": desc,
    }


def make_public(drive, file_id):
    """Torna o arquivo acessível por link público e retorna a URL direta."""
    drive.permissions().create(
        fileId=file_id,
        body={"role": "reader", "type": "anyone"},
    ).execute()
    return f"https://drive.google.com/uc?export=download&id={file_id}"


def move_to_posted(drive, file_id):
    """Move o arquivo da pasta 'fila' para 'ja_postado' (não exige ser dono do arquivo).
    Também força a atualização de 'modifiedTime': o Drive NÃO atualiza esse campo
    automaticamente só por reparentar um arquivo, e obter_ultimo_perfil_postado()
    depende dele pra saber qual foi o post mais recente."""
    agora = datetime.datetime.now(datetime.timezone.utc).isoformat()
    drive.files().update(
        fileId=file_id,
        addParents=GDRIVE_POSTED_FOLDER_ID,
        removeParents=GDRIVE_FOLDER_ID,
        body={"modifiedTime": agora},
        fields="id, parents, modifiedTime",
    ).execute()


# ---------- LEGENDA COM IA ----------
# Legenda fixa usada quando o post veio sem .description (sem legenda original).
# Nesses casos a IA não tem nenhum contexto real sobre a mídia e acabava gerando
# sempre o mesmo texto genérico — melhor um padrão curto e assumido.
LEGENDA_PADRAO = "Ossss \U0001F44A"

# O Instagram limita a 5 hashtags por post desde dez/2025 — tags além disso são
# ignoradas e o post perde distribuicao. Sao 4 aqui + a #IG_HASHTAG somada no
# final da funcao, fechando exatamente 5.
HASHTAGS_PADRAO = "#jiujitsu #bjj #grappling #martialarts"


def limitar_hashtags(texto, maximo):
    """Mantem no maximo `maximo` hashtags no texto, preservando as primeiras."""
    vistas = 0

    def _sub(m):
        nonlocal vistas
        vistas += 1
        return m.group(0) if vistas <= maximo else ""

    texto = re.sub(r"#[\w]+", _sub, texto)
    # limpa espacos/linhas que sobraram onde as hashtags foram removidas
    texto = re.sub(r"[ \t]+", " ", texto)
    texto = re.sub(r"\n{3,}", "\n\n", texto)
    return texto.strip()


def gerar_legenda(nome_arquivo, legenda_original=None):
    # Sem legenda original: não chama a IA, usa o padrão fixo.
    if not legenda_original:
        return f"{LEGENDA_PADRAO}\n\n{HASHTAGS_PADRAO}\n#{IG_HASHTAG}"

    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

    if legenda_original:
        prompt = f"""
        Here is the original caption from an Instagram post about {CAPTION_TOPIC}
        ---
        {legenda_original}
        ---
        Lightly rewrite it: keep the same context and meaning, but change the
        wording so it reads as original content.
        Use simple, everyday, human vocabulary — write like a real person
        talking casually, not like marketing copy or an ad. Avoid fancy words,
        corporate tone, or anything that sounds AI-generated.
        Write it in English, direct and motivational tone.
        If the original caption tags or mentions anyone (any "@username"),
        keep that exact "@username" mention in the rewritten caption — do not
        remove, change, or paraphrase it.
        Include EXACTLY 4 relevant hashtags at the end — no more than 4.
        Reply with ONLY the final caption, no explanations.
        """
    else:
        prompt = f"""
        Write a short Instagram caption for {CAPTION_TOPIC}
        File name/context: {nome_arquivo}
        Use simple, everyday, human vocabulary — write like a real person
        talking casually, not like marketing copy or an ad.
        Write the caption in English, direct and motivational tone.
        Include EXACTLY 4 relevant hashtags at the end — no more than 4.
        Reply with ONLY the final caption, no explanations.
        """

    msg = client.messages.create(
        model="claude-sonnet-4-6",
        max_tokens=300,
        messages=[{"role": "user", "content": prompt}],
    )
    legenda = msg.content[0].text.strip()

    # Reforço em código: garante que nenhuma @menção da legenda original se perca,
    # mesmo se a IA não seguir a instrução à risca.
    if legenda_original:
        mencoes_originais = re.findall(r"@[\w.]+", legenda_original)
        for mencao in mencoes_originais:
            if mencao not in legenda:
                legenda += f" {mencao}"

    # Trava em codigo: mesmo pedindo 4 no prompt, o modelo as vezes devolve mais.
    # Mantem as 4 primeiras e descarta o excedente (a #IG_HASHTAG e somada depois,
    # fechando o limite de 5 do Instagram).
    legenda = limitar_hashtags(legenda, 4)

    return f"{legenda}\n#{IG_HASHTAG}"


# ---------- INSTAGRAM: CHAMADA COMUM ----------
def chamar_graph(endpoint, payload, descricao=""):
    """POST na Graph API mostrando a mensagem de erro do Instagram quando falha.
    Sem isto, o raise_for_status() estourava so com '400 Bad Request' e o motivo
    real (token, URL da midia inacessivel, formato recusado) ficava escondido."""
    r = requests.post(endpoint, data=payload, timeout=60)
    if r.status_code != 200:
        print(f"  ERRO do Instagram em {descricao or endpoint}:")
        print(f"  HTTP {r.status_code} -> {r.text}")
        # mostra tambem a URL da midia enviada, sem o token
        for campo in ("image_url", "video_url"):
            if campo in payload:
                print(f"  {campo} enviada: {payload[campo]}")
    r.raise_for_status()
    return r.json()["id"]


# ---------- INSTAGRAM: POST SIMPLES ----------
def criar_container_simples(media_url, caption, is_video):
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

    return chamar_graph(endpoint, payload, "post simples")


# ---------- INSTAGRAM: CARROSSEL ----------
def criar_child_container(media_url, is_video):
    """Container filho de um item do carrossel. Sem legenda — a legenda vai só no pai.
    Vídeos em carrossel usam media_type=VIDEO (não REELS, que só existe para post simples)."""
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media"
    payload = {
        "is_carousel_item": "true",
        "access_token": IG_ACCESS_TOKEN,
    }
    if is_video:
        payload["media_type"] = "VIDEO"
        payload["video_url"] = media_url
    else:
        payload["image_url"] = media_url

    return chamar_graph(endpoint, payload, "item de carrossel")


def criar_container_carrossel(children_ids, caption):
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media"
    payload = {
        "media_type": "CAROUSEL",
        "children": ",".join(children_ids),
        "caption": caption,
        "access_token": IG_ACCESS_TOKEN,
    }
    return chamar_graph(endpoint, payload, "container pai do carrossel")


# ---------- INSTAGRAM: STORY ----------
def criar_container_story(media_url, is_video):
    """Stories não aceitam legenda nem link/sticker via API — só a mídia em si."""
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{IG_USER_ID}/media"
    payload = {
        "media_type": "STORIES",
        "access_token": IG_ACCESS_TOKEN,
    }
    if is_video:
        payload["video_url"] = media_url
    else:
        payload["image_url"] = media_url

    return chamar_graph(endpoint, payload, "story")


def repostar_no_story(media_url, is_video, descricao=""):
    """Publica a mesma mídia do post recém-feito também no Story.
    Não interrompe o fluxo principal se falhar — só avisa no log."""
    try:
        container_id = criar_container_story(media_url, is_video)
        aguardar_processamento(container_id, descricao=f"story de {descricao}")
        publicar(container_id)
        print(f"  Repostado no Story: {descricao}")
    except Exception as e:
        print(f"  AVISO: falha ao repostar no Story ({descricao}): {e}")


# ---------- COMUM ----------
def aguardar_processamento(container_id, timeout=600, descricao=""):
    """Necessário para vídeos (e para o container pai de carrossel) - espera status FINISHED.
    Em caso de erro, mostra o motivo retornado pelo Instagram, não só o ID do container."""
    endpoint = f"https://graph.instagram.com/{GRAPH_VERSION}/{container_id}"
    start = time.time()
    while time.time() - start < timeout:
        r = requests.get(
            endpoint,
            params={
                "fields": "status_code,status",
                "access_token": IG_ACCESS_TOKEN,
            },
        )
        dados = r.json()
        status = dados.get("status_code")
        if status == "FINISHED":
            return True
        if status == "ERROR":
            detalhe = dados.get("status", "sem detalhes retornados pela API")
            raise Exception(
                f"Erro no processamento do container {descricao or container_id}: {detalhe}"
            )
        time.sleep(10)
    raise TimeoutError(
        f"Timeout ({timeout}s) esperando processamento de {descricao or container_id}."
    )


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
    grupo = get_next_group(drive)

    if not grupo or not grupo["conteudo"]:
        print("Fila vazia. Nada para postar.")
        return

    # O Instagram aceita no máximo 10 itens por carrossel. Publica os 10 primeiros;
    # o grupo inteiro é movido para 'ja_postado' no final do mesmo jeito.
    todos_itens = grupo["conteudo"]
    conteudo = todos_itens[:10]
    if len(todos_itens) > 10:
        print(f"  Carrossel com {len(todos_itens)} itens: publicando os 10 primeiros (limite do Instagram).")
    is_carrossel = len(conteudo) > 1

    print(f"Processando grupo {grupo['prefixo']}: {len(conteudo)} item(ns) de conteúdo "
          f"({'CARROSSEL' if is_carrossel else 'post simples'})")

    legenda_original = None
    if grupo["desc"]:
        bruto = drive.files().get_media(fileId=grupo["desc"]["id"]).execute()
        legenda_original = bruto.decode("utf-8", errors="ignore")

    legenda = gerar_legenda(conteudo[0]["name"], legenda_original)

    primeiro_url, primeiro_is_video = None, None

    if is_carrossel:
        children_ids = []
        for item in conteudo:
            is_video = item["mimeType"].startswith("video/")
            url_publica = make_public(drive, item["id"])
            if primeiro_url is None:
                primeiro_url, primeiro_is_video = url_publica, is_video
            child_id = criar_child_container(url_publica, is_video)
            aguardar_processamento(child_id, descricao=item["name"])
            children_ids.append(child_id)
            print(f"  Container filho criado: {item['name']} -> {child_id}")

        container_id = criar_container_carrossel(children_ids, legenda)
        aguardar_processamento(container_id, descricao="container pai do carrossel")
    else:
        item = conteudo[0]
        is_video = item["mimeType"].startswith("video/")
        url_publica = make_public(drive, item["id"])
        primeiro_url, primeiro_is_video = url_publica, is_video
        container_id = criar_container_simples(url_publica, legenda, is_video)
        aguardar_processamento(container_id, descricao=item["name"])

    resultado = publicar(container_id)
    print(f"Publicado com sucesso: {resultado}")

    if REPOST_TO_STORY_ON_PUBLISH:
        repostar_no_story(primeiro_url, primeiro_is_video, descricao=conteudo[0]["name"])

    for item in todos_itens + grupo["thumbs"]:
        move_to_posted(drive, item["id"])
    if grupo["desc"]:
        move_to_posted(drive, grupo["desc"]["id"])

    print(f"Grupo {grupo['prefixo']} movido para 'ja_postado' "
          f"({len(conteudo)} item(ns) de conteúdo, {len(grupo['thumbs'])} thumbnail(s)).")


if __name__ == "__main__":
    main()
