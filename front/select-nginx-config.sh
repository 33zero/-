#!/bin/sh
set -eu

cert="/etc/nginx/certs/fullchain.pem"
key="/etc/nginx/certs/privkey.pem"

if [ -s "$cert" ] && [ -s "$key" ]; then
    cp /etc/nginx/templates/https.conf /etc/nginx/conf.d/default.conf
    echo "TLS certificates found; starting HTTPS mode."
else
    echo "TLS certificates not found; starting HTTP mode on port 80."
fi
