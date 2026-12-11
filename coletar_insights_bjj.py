"""
Coleta o desempenho de cada post publicado e grava num CSV.

DE ONDE VEM O CRUZAMENTO
------------------------
Quando o instagram_auto_post.py publica, ele grava no arquivo do Drive duas
propriedades: ig_media_id e ig_postado_em. Este script le a pasta
ja_postados_bjj, pega os arquivos que tem essas propriedades e consulta as
metricas de cada media. Do NOME do arquivo saem o perfil de origem e se era
video ou foto. Dai o CSV responde o que interessa: qual perfil-fonte rende
mais, que horario rende mais, video x foto.

O CSV e reescrito do zero a cada execucao, sempre com os numeros mais recentes
de cada post — views continuam subindo por dias, entao um post medido 1 dia
depois esta subestimado. Por isso tambem gravamos 'dias_desde_post': compare
posts com idade parecida.

VARIAVEIS DE AMBIENTE
---------------------
GDRIVE_POSTED_FOLDER_ID   id da pasta ja_postados_bjj
IG_ACCESS_TOKEN           token do Instagram (o mesmo da postagem)
CSV_SAIDA                 opcional, padrao desempenho_bjj.csv
"""

import csv
import datetime
import json
import os
import re
import sys
import urllib.parse
import urllib.request

from googleapiclient.discovery import build
from google.oauth2 import service_account

GDRIVE_POSTED_FOLDER_ID = os.environ["GDRIVE_POSTED_FOLDER_ID"]
IG_ACCESS_TOKEN = os.environ["IG_ACCESS_TOKEN"]
CSV_SAIDA = os.environ.get("CSV_SAIDA", "desempenho_bjj.csv")
GRAPH_VERSION = os.environ.get("GRAPH_VERSION", "v21.0")

SERVICE_ACCOUNT_FILE = "service_account.json"
SCOPES = ["https://www.googleapis.com/auth/drive"]

# 'impressions' e 'plays' foram descontinuadas em 2025; 'views' as substituiu.
METRICAS = ["views", "reach", "likes", "comments", "shares", "saved",
            "total_interactions"]

EXT_VIDEO = (".mp4", ".mov", ".webm")
RE_ITEM = re.compile(r"^(\d+)_(.+?)__(.+?)__(.+)\.([^.]+)$")

COLUNAS = ["postado_em", "dias_desde_post", "perfil", "tipo", "prefixo",
           "media_id", "permalink"] + METRICAS + ["erro"]


def get_drive():
    creds = service_account.Credentials.from_service_account_file(
        SERVICE_ACCOUNT_FILE, scopes=SCOPES)
    return build("drive", "v3", credentials=creds)


def listar(drive):
    arquivos, token = [], None
    while True:
        r = drive.files().list(
            q=f"'{GDRIVE_POSTED_FOLDER_ID}' in parents and trashed = false",
            fields="nextPageToken, files(id, name, appProperties)",
            pageSize=1000, pageToken=token,
        ).execute()
        arquivos.extend(r.get("files", []))
        token = r.get("nextPageToken")
        if not token:
            return arquivos


def pegar(url):
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def insights(media_id):
    base = f"https://graph.instagram.com/{GRAPH_VERSION}/{media_id}"
    saida = {m: "" for m in METRICAS}
    saida["permalink"] = ""
    saida["erro"] = ""

    try:
        campos = urllib.parse.urlencode(
            {"fields": "permalink,media_product_type",
             "access_token": IG_ACCESS_TOKEN})
        saida["permalink"] = pegar(f"{base}?{campos}").get("permalink", "")
    except Exception as e:
        saida["erro"] = f"permalink: {e}"

    try:
        q = urllib.parse.urlencode({"metric": ",".join(METRICAS),
                                    "access_token": IG_ACCESS_TOKEN})
        dados = pegar(f"{base}/insights?{q}")
        for item in dados.get("data", []):
            valores = item.get("values") or []
            if valores:
                saida[item["name"]] = valores[0].get("value", "")
    except Exception as e:
        # Uma metrica indisponivel derruba a chamada inteira (foto nao tem
        # 'shares', por exemplo). Tenta de novo, uma a uma, pra salvar o resto.
        for m in METRICAS:
            try:
                q = urllib.parse.urlencode({"metric": m,
                                            "access_token": IG_ACCESS_TOKEN})
                dados = pegar(f"{base}/insights?{q}")
                v = (dados.get("data") or [{}])[0].get("values") or [{}]
                saida[m] = v[0].get("value", "")
            except Exception:
                saida[m] = ""
        if not any(saida[m] != "" for m in METRICAS):
            saida["erro"] = f"insights: {e}"
    return saida


def main():
    drive = get_drive()
    arquivos = listar(drive)

    alvos = []
    for f in arquivos:
        props = f.get("appProperties") or {}
        mid = props.get("ig_media_id")
        if not mid:
            continue
        m = RE_ITEM.match(f["name"])
        alvos.append({
            "media_id": mid,
            "postado_em": props.get("ig_postado_em", ""),
            "perfil": m.group(4) if m else "desconhecido",
            "prefixo": m.group(1) if m else "",
            "tipo": "video" if f["name"].lower().endswith(EXT_VIDEO) else "foto",
        })

    if not alvos:
        print("Nenhum post com id de publicação anotado ainda.")
        print("Isso é esperado: só os posts publicados a partir de agora são "
              "marcados. Volte a rodar daqui a alguns dias.")
        return 0

    alvos.sort(key=lambda a: a["postado_em"], reverse=True)
    print(f"{len(alvos)} post(s) publicados para medir.")

    agora = datetime.datetime.now(datetime.timezone.utc)
    linhas, falhas = [], 0
    for i, alvo in enumerate(alvos, 1):
        dados = insights(alvo["media_id"])
        if dados["erro"]:
            falhas += 1

        dias = ""
        if alvo["postado_em"]:
            try:
                quando = datetime.datetime.fromisoformat(alvo["postado_em"])
                dias = round((agora - quando).total_seconds() / 86400, 1)
            except ValueError:
                pass

        linha = {**alvo, **dados, "dias_desde_post": dias}
        linhas.append(linha)
        if i % 20 == 0:
            print(f"  {i}/{len(alvos)}")

    with open(CSV_SAIDA, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUNAS, extrasaction="ignore")
        w.writeheader()
        w.writerows(linhas)

    print(f"\n{CSV_SAIDA} escrito: {len(linhas)} linha(s), {falhas} com erro.")
    resumo(linhas)
    return 0


def resumo(linhas):
    """Imprime o que o CSV ja diz, pra nao precisar abrir planilha pra ver."""
    def num(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    por_perfil = {}
    por_tipo = {}
    for l in linhas:
        v = num(l.get("views"))
        if v is None:
            continue
        por_perfil.setdefault(l["perfil"], []).append(v)
        por_tipo.setdefault(l["tipo"], []).append(v)

    if not por_perfil:
        return

    print("\nMédia de views por tipo:")
    for tipo, vs in sorted(por_tipo.items(), key=lambda kv: -sum(kv[1]) / len(kv[1])):
        print(f"  {tipo:6} {sum(vs)/len(vs):8.0f}  ({len(vs)} post(s))")

    print("\nMédia de views por perfil de origem (mínimo 3 posts):")
    ranking = [(p, sum(vs) / len(vs), len(vs))
               for p, vs in por_perfil.items() if len(vs) >= 3]
    for p, media, n in sorted(ranking, key=lambda t: -t[1]):
        print(f"  {p:28} {media:8.0f}  ({n} post(s))")
    if not ranking:
        print("  (ainda não há perfil com 3 posts medidos)")


if __name__ == "__main__":
    sys.exit(main())
