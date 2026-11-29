# Secrets live in Secrets Manager. Values are generated here and so sit in Terraform state:
# keep the state private (S3 bucket private + encrypted, or a local file that never leaves your machine).
# Nothing is written to files in the repository. Only the api, sweeper, relay and migrate tasks receive them.
resource "random_password" "session" {
  length  = 64
  special = false
}

# SECRET_BOX_KEY: key for the encrypted copy of handover codes / tracking ids that ops can view again. Any string works
# (the app hashes it into a Fernet key). Changing it later makes stored ciphertexts unreadable ("regenerate to view").
resource "random_password" "secret_box" {
  length  = 64
  special = false
}

# TRACKING_ID_SECRET: HMAC key for stored tracking ids. Changing it invalidates existing tracking links.
resource "random_password" "tracking" {
  length  = 64
  special = false
}

resource "aws_secretsmanager_secret" "database_url" {
  name_prefix = "${local.name}/database-url-"
}

resource "aws_secretsmanager_secret_version" "database_url" {
  secret_id     = aws_secretsmanager_secret.database_url.id
  secret_string = "postgresql+psycopg://${aws_db_instance.main.username}:${random_password.db.result}@${aws_db_instance.main.address}:5432/${aws_db_instance.main.db_name}?sslmode=require"
}

resource "aws_secretsmanager_secret" "session" {
  name_prefix = "${local.name}/session-secret-"
}

resource "aws_secretsmanager_secret_version" "session" {
  secret_id     = aws_secretsmanager_secret.session.id
  secret_string = random_password.session.result
}

resource "aws_secretsmanager_secret" "secret_box" {
  name_prefix = "${local.name}/secret-box-key-"
}

resource "aws_secretsmanager_secret_version" "secret_box" {
  secret_id     = aws_secretsmanager_secret.secret_box.id
  secret_string = random_password.secret_box.result
}

resource "aws_secretsmanager_secret" "tracking" {
  name_prefix = "${local.name}/tracking-id-secret-"
}

resource "aws_secretsmanager_secret_version" "tracking" {
  secret_id     = aws_secretsmanager_secret.tracking.id
  secret_string = random_password.tracking.result
}
