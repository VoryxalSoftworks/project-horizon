-- Runs once, when the postgres volume is first created. Sandbox keeps the same databases on its one
-- CloudNativePG instance (13-hosting-substrates-and-sandbox §5.1). Locally, Temporal's dev server uses
-- its own SQLite file instead of a `temporal` database.
CREATE DATABASE keycloak;
