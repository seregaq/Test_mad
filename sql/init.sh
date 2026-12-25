#!/bin/sh
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v shop_password="$STORE_PASSWORD" -v mock_password="$PROVIDER_PASSWORD" <<'EOS'
CREATE ROLE store_user LOGIN PASSWORD :'shop_password';
CREATE ROLE provider_user LOGIN PASSWORD :'mock_password';
CREATE DATABASE store_db OWNER store_user;
CREATE DATABASE provider_db OWNER provider_user;
REVOKE CONNECT ON DATABASE store_db FROM PUBLIC;
REVOKE CONNECT ON DATABASE provider_db FROM PUBLIC;
GRANT CONNECT ON DATABASE store_db TO store_user;
GRANT CONNECT ON DATABASE provider_db TO provider_user;
EOS
