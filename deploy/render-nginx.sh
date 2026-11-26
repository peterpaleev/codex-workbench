#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 2 || $# -gt 4 ]]; then
    printf 'Usage: %s DOMAIN INSTANCE [WEB_PORT [TLS_LISTEN]]\n' "$0" >&2
    exit 2
fi

domain=$1
instance=$2
web_port=${3:-18893}
tls_listen=${4:-}
domain_pattern='^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$'
instance_pattern='^[a-z0-9][a-z0-9-]{0,19}$'
port_pattern='^[1-9][0-9]{0,4}$'
if [[ ! $domain =~ $domain_pattern || ${#domain} -gt 253 || ! $instance =~ $instance_pattern ||
      ! $web_port =~ $port_pattern || $web_port -gt 65535 ]]; then
    printf 'Invalid domain, instance, or web port.\n' >&2
    exit 2
fi
if [[ -n $tls_listen && $tls_listen != 443 ]]; then
    tls_port=${tls_listen#127.0.0.1:}
    if [[ $tls_listen != 127.0.0.1:* || ! $tls_port =~ $port_pattern || $tls_port -gt 65535 || $tls_port == "$web_port" ]]; then
        printf 'TLS_LISTEN must be 443 or a separate 127.0.0.1 port.\n' >&2
        exit 2
    fi
fi

cat <<NGINX
server {
    listen 80;
    server_name $domain;
    access_log off;
    server_tokens off;

    location ^~ /.well-known/acme-challenge/ {
        root /var/www/codex-workbench/$instance;
        try_files \$uri =404;
    }

    location / {
NGINX
if [[ -z $tls_listen ]]; then
    printf '        return 503;\n'
else
    printf '        return 308 https://%s%s;\n' "$domain" "\$request_uri"
fi
printf '    }\n}\n'

if [[ -z $tls_listen ]]; then
    exit 0
fi

cat <<NGINX

server {
    listen $tls_listen ssl;
    server_name $domain;
    ssl_certificate /etc/letsencrypt/live/$domain/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$domain/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log off;
    server_tokens off;
    client_max_body_size 25m;
    add_header Strict-Transport-Security "max-age=31536000" always;

    location / {
        proxy_pass http://127.0.0.1:$web_port;
        proxy_http_version 1.1;
        proxy_set_header Host $domain;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_read_timeout 95s;
    }
}
NGINX
