# Secrets live in Secrets Manager. Values are generated here and so sit in Terraform state:
# keep the state bucket private and encrypted. Nothing is written to files in the repository.
resource "random_password" "session" {
  length  = 64
  special = false
}

resource "aws_secretsmanager_secret" "database_url" {
  name_prefix = "${local.name}/database-url-"
}

resource "aws_secretsmanager_secret_version" "database_url" {
  secret_id     = aws_secretsmanager_secret.database_url.id
  secret_string = "postgresql+psycopg://${aws_db_instance.main.username}:${random_password.db.result}@${aws_db_instance.main.address}:5432/${aws_db_instance.main.db_name}"
}

resource "aws_secretsmanager_secret" "session" {
  name_prefix = "${local.name}/session-secret-"
}

resource "aws_secretsmanager_secret_version" "session" {
  secret_id     = aws_secretsmanager_secret.session.id
  secret_string = random_password.session.result
}
