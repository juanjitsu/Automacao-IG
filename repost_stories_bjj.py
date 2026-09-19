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
    """Bus
