name: Instagram Repost Stories (BJJ)

# Reposta 1 post antigo por execução, 5x ao dia, em horários espalhados entre
# (e fora de) os horários dos posts do feed (post_bjj.yml: 09:00 / 15:00 / 20:00 BRT).
# O controle de quem já foi repostado (stories_postados_bjj.txt) é commitado de
# volta no repositório a cada execução, porque o GitHub Actions não guarda estado
# entre execuções sozinho.

on:
  schedule:
    - cron: "0 11 * * *"   # 08:00 BRT
    - cron: "0 14 * * *"   # 11:00 BRT
    - cron: "0 16 * * *"   # 13:00 BRT
    - cron: "0 20 * * *"   # 17:00 BRT
    - cron: "0 22 * * *"   # 19:00 BRT
  workflow_dispatch:

permissions:
  contents: write

jobs:
  repost:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install dependencies
        run: pip install requests

      - name: Run story repost script
        env:
          IG_USER_ID_BJJ: ${{ secrets.IG_USER_ID_BJJ }}
          IG_ACCESS_TOKEN_BJJ: ${{ secrets.IG_ACCESS_TOKEN_BJJ }}
          PYTHONUNBUFFERED: "1"
        run: python repost_stories_bjj.py

      - name: Commit tracking file
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "github-actions[bot]@users.noreply.github.com"
          git add stories_postados_bjj.txt
          git diff --staged --quiet || git commit -m "Atualiza controle de stories repostados (BJJ)"
          for i in 1 2 3 4 5; do
            git pull --rebase origin main && git push && break
            echo "Push falhou (tentativa $i), tentando de novo..."
            sleep 5
          done
