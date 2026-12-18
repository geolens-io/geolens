#!/usr/bin/env bash
set -euo pipefail
umask 077

pg=$(openssl rand -hex 16)
jwt=$(openssl rand -hex 32)
admin=$(openssl rand -hex 16)
for value in "$pg" "$jwt" "$admin"; do
  echo "::add-mask::$value"
done
sed -E \
  -e "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$pg|" \
  -e "s|^JWT_SECRET_KEY=.*|JWT_SECRET_KEY=$jwt|" \
  -e "s|^GEOLENS_ADMIN_PASSWORD=.*|GEOLENS_ADMIN_PASSWORD=$admin|" \
  .env.example > .env
echo "DATABASE_SSL_MODE=disable" >> .env
echo "GEOLENS_E2E_ALLOW_PRIVATE_OAUTH_ENDPOINTS=true" >> .env
mock_client=$(openssl rand -hex 16)
mock_secret=$(openssl rand -hex 32)
echo "MOCK_OAUTH_CLIENT_ID=$mock_client" >> .env
echo "MOCK_OAUTH_CLIENT_SECRET=$mock_secret" >> .env
for value in "$mock_client" "$mock_secret"; do
  echo "::add-mask::$value"
done
{
  echo "COMPOSE_PROFILES=mock-oauth"
  echo "MOCK_OAUTH_CLIENT_ID=$mock_client"
  echo "MOCK_OAUTH_CLIENT_SECRET=$mock_secret"
} >> "$GITHUB_ENV"

# Compose prefers the exported username to the template's empty default.
{
  echo "GEOLENS_ADMIN_USERNAME=admin"
  echo "GEOLENS_ADMIN_PASSWORD=$admin"
} >> "$GITHUB_ENV"
