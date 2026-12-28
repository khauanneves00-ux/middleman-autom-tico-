MIDDLEMAN — PACOTE PARA DISCLOUD

1. Envie o ZIP deste pacote para a Discloud.
2. Na área de variáveis/Environment Variables da aplicação, crie:
   Nome: DISCORD_TOKEN
   Valor: TOKEN DO SEU BOT DO DISCORD
3. Salve a variável e inicie/reinicie a aplicação.

O código também aceita BOT_TOKEN ou TOKEN, mas DISCORD_TOKEN é o nome recomendado.
Não coloque o token dentro do main.py e não compartilhe o token com ninguém.

REQUISITO DO DISCORD:
No Discord Developer Portal > sua aplicação > Bot, habilite
MESSAGE CONTENT INTENT. O código usa esse intent no fluxo de mensagens.

ARQUIVOS:
- main.py: bot e todos os sistemas originais do arquivo enviado.
- requirements.txt: dependência discord.py com suporte a Components V2.
- discloud.config: define o tipo bot e o arquivo principal.
- intermediacao.db: será criado automaticamente no primeiro início.

BANCO DE DADOS:
Por padrão, o SQLite é criado ao lado do main.py. Também é possível definir
DATABASE_PATH nas variáveis da aplicação para apontar para outro caminho
gravável/persistente disponibilizado pela hospedagem.

OBSERVAÇÃO FUNCIONAL:
Este pacote prepara a hospedagem e a leitura do token. Ele não adiciona
gateway de pagamento, cobrança Pix ou liberação automática de valores;
essas funções não existem no código original.
