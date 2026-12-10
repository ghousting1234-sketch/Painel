# Mystrix FC

Site independente do Mystrix FC para Ragdoll Soccer.

## O que já vem no projeto
- Página pública do clube e elenco aprovado.
- Ficha de recrutamento com imagem da carta OVR e print da skin.
- Painel privado do técnico para aprovar/recusar fichas.
- Gestão de posição, camisa e OVR conferido manualmente.
- Campo tático com atletas arrastáveis e atualização pública em poucos segundos.
- Banco SQLite persistido em volume Railway.

## Variáveis obrigatórias
- \`COACH_PASSWORD\`: senha privada do técnico.
- \`MYSTRIX_DB_PATH=/data/mystrix.sqlite3\`: caminho do banco dentro do volume.
- \`PORT=8080\`: porta HTTP.

## Executar localmente
\`\`\`bash
python -m pip install -r requirements.txt
COACH_PASSWORD='defina-uma-senha-forte' MYSTRIX_DB_PATH='./data/mystrix.sqlite3' python app.py
\`\`\`

Abra \`/\` para o site público e \`/coach\` para o painel privado.

As imagens da carta OVR ficam privadas para a avaliação do técnico. A imagem da skin só aparece publicamente depois que a ficha é aprovada. O sistema não inventa nem lê OVR automaticamente: a confirmação é manual.
