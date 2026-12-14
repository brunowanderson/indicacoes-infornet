# Controle de indicações — InforNet

Sistema web para controlar as indicações dos técnicos e as comissões (por padrão, 50% da 1ª mensalidade), integrado ao SGP.

## O que ele faz

- **Técnicos**: cada técnico recebe um **link pessoal** (sem senha). Pelo celular, ele registra a indicação e acompanha o andamento e o quanto tem a receber.
- **Consulta ao SGP na hora da indicação**: cliente ativo (ou suspenso) é bloqueado. Ex-cliente entra como "Retorno". CPF já indicado por outro técnico é recusado, porque vale a primeira indicação.
- **Sincronização automática** (a cada 1 h, a cada 6 h ou 1 vez por dia, às 06:00):
  1. Quando aparece um **contrato ativo novo** para o CPF, a indicação passa para *Aguardando 1ª mensalidade*. Contratos antigos de ex-cliente são ignorados.
  2. Quando a **1ª fatura desse contrato aparece paga**, a comissão é liberada com o valor da fatura × percentual.
  3. Se o cliente cancelar depois, a indicação recebe a marca "Cancelou depois" e a comissão é mantida.
- **Fechamento do mês**: mostra o total por técnico, com a chave PIX e o botão "Marcar como pago", e guarda o histórico dos meses.
- **Ajuste manual**: em qualquer indicação dá para corrigir a etapa, o contrato, o valor e a comissão.
- **Diagnóstico**: mostra a resposta bruta do SGP para um CPF e como o sistema a interpretou.

A integração com o SGP só **lê** dados e não altera nada lá. Endpoints usados (podem ser alterados em Configurações → Avançado):

- `POST /api/ura/consultacliente/` — contratos do CPF (status 1 = ativo, 2 = inativo, 4 = suspenso)
- `POST /api/ura/titulos/` — títulos/faturas do CPF

## Instalação com Docker (recomendado)

Na VM/servidor (Debian/Ubuntu), com Docker instalado:

```bash
# copie a pasta indicacoes-infornet para o servidor, por exemplo em /opt
cd /opt/indicacoes-infornet
docker compose up -d --build
```

Depois acesse `http://IP-DO-SERVIDOR:8080`. No primeiro acesso o sistema pede para criar o usuário administrador.

Os dados (banco SQLite) ficam em `./dados`. Para fazer **backup**, basta copiar essa pasta.

Atualizar depois de mudar o código: `docker compose up -d --build`

## Instalação sem Docker (systemd)

```bash
apt install -y python3-venv
useradd -r -m -d /opt/indicacoes indicacoes
cp -r app /opt/indicacoes/app
python3 -m venv /opt/indicacoes/venv
/opt/indicacoes/venv/bin/pip install -r requirements.txt
mkdir -p /opt/indicacoes/dados && chown -R indicacoes /opt/indicacoes
cp indicacoes.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now indicacoes
```

Use sempre **1 worker** no gunicorn (`-w 1`): a sincronização automática roda dentro do processo.

## Configurar o SGP

1. No SGP: **Administração → Integrações → Tokens**. Crie um token para um app (exemplo: `indicacoes`), com permissão de consulta de clientes e de títulos.
2. No sistema: **Configurações** → preencha o endereço do SGP (exemplo: `https://infornet.sgp.net.br`), o nome do app e o token. Clique em **Testar conexão**, de preferência com o CPF de um cliente real.
3. Abra **Configurações → Diagnóstico** com o CPF de um cliente que já pagou alguma fatura e confira em "Como o sistema entendeu" se os títulos aparecem com `pago: true`, valor e vencimento. Se algo vier vazio, mande a resposta bruta (sem os dados pessoais) para ajustar a leitura.

O servidor precisa conseguir acessar o SGP. Se o acesso de vocês ao SGP passa pela VPN, o servidor também precisa estar nela ou ter rota até ele.

## Segurança

- Os técnicos acessam pelo link pessoal, então o sistema precisa estar acessível pela internet. Coloque-o atrás de **HTTPS**: Nginx/Caddy com Let's Encrypt, ou Cloudflare Tunnel. Não exponha a porta 8080 diretamente.
- O token do SGP fica só no banco do servidor (`dados/indicacoes.db`, com permissão 600) e nunca é mostrado de volta na tela.
- Se o link de um técnico vazar: **Técnicos → Editar → Gerar link novo**.
- Login com limite de tentativas. Todas as ações usam proteção contra CSRF.
- Administradores extras: menu **Conta**.
